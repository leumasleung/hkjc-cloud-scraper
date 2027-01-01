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


def _lookup_sheet_today_meeting(ss, today_slash: str):
    """若 Google Sheets《當日排位與晨操》已有今日賽日排位，回傳 (racecourse, max_race)。"""
    if ss is None or not today_slash:
        return None
    try:
        ws_card = ss.worksheet("當日排位與晨操")
        rows = ws_card.get_all_values()[1:]
        rnos = []
        course_found = ""
        for r in rows:
            if len(r) >= 4 and str(r[1]).strip() == today_slash:
                try:
                    rnos.append(int(re.sub(r"[^\d]", "", str(r[3]))))
                except ValueError:
                    pass
                c_txt = str(r[2]).strip().upper()
                if "HV" in c_txt or "跑馬地" in c_txt or "谷" in c_txt:
                    course_found = "HV"
                elif "ST" in c_txt or "沙田" in c_txt:
                    course_found = "ST"
        if rnos:
            return (course_found or "ST", max(rnos))
    except Exception:
        pass
    return None


def resolve_active_meeting_date(
    combined_html: str,
    env_date: str = "",
    now_hkt: datetime | None = None,
    sheet_today_info: tuple | None = None,
) -> str:
    """從 HKJC 排位頁 HTML 安全解析本地目標賽日：排除海外轉播賽(S1/S2等)與過期賽日，賽日 23:30 HKT 前強制鎖定今日。"""
    if env_date:
        return env_date.strip().replace("-", "/")
    now_dt = now_hkt or datetime.now(HKT)
    today_slash = now_dt.strftime("%Y/%m/%d")
    before_cutoff = (now_dt.hour < 23) or (now_dt.hour == 23 and now_dt.minute < 30)
    html_src = combined_html or ""

    local_dates = []
    for pat in (
        r"racedate=(\d{4}/\d{2}/\d{2})[^\"'<>\s]{0,120}?Racecourse=(?:ST|HV)\b",
        r"Racecourse=(?:ST|HV)[^\"'<>\s]{0,120}?racedate=(\d{4}/\d{2}/\d{2})",
    ):
        for d in re.findall(pat, html_src, flags=re.I):
            if d not in local_dates:
                local_dates.append(d)
    for y, m, dd in re.findall(
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日[^<\n]{0,40}?(?:跑馬地|沙田)",
        html_src,
    ):
        d_norm = f"{int(y):04d}/{int(m):02d}/{int(dd):02d}"
        if d_norm not in local_dates:
            local_dates.append(d_norm)

    if local_dates:
        candidates = local_dates
    else:
        candidates = []
        for d in re.findall(r"racedate=(\d{4}/\d{2}/\d{2})", html_src, flags=re.I):
            if d not in candidates:
                candidates.append(d)

    # 雙重鎖定：只要未過賽日 23:30 HKT，且頁面或 Sheets 顯示今日有賽事，優先鎖定今日！
    if before_cutoff and (today_slash in candidates or sheet_today_info is not None):
        return today_slash

    upcoming = sorted(d for d in candidates if d >= today_slash)
    if upcoming:
        return upcoming[0]
    return candidates[0] if candidates else ""


def detect_active_meeting(page, ss=None):
    """每日自動偵測最新活躍賽日（不限星期幾、不限沙田或谷草）與第 1 場開跑時間；賽日當日 23:30 前強制鎖定今日。"""
    safe_goto(page, "https://racing.hkjc.com/zh-hk/local/information/racecard", wait_table_ms=12000)
    html = page.content()
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text(" ", strip=True)
    combined = page.url + "\n" + html

    now_hkt = datetime.now(HKT)
    today_slash = now_hkt.strftime("%Y/%m/%d")
    env_date = os.environ.get("RACE_DATE", "").strip().replace("-", "/")
    sheet_today_info = None if env_date else _lookup_sheet_today_meeting(ss, today_slash)

    r_date = resolve_active_meeting_date(
        combined,
        env_date=env_date,
        now_hkt=now_hkt,
        sheet_today_info=sheet_today_info,
    )

    # 若預設頁面跳到明日（例如連跑日 12/26 下午跳去 12/27），改開目標賽日排位頁取得正確馬場與場數
    page_first_match = re.search(r"racedate=(\d{4}/\d{2}/\d{2})", combined)
    page_first_date = page_first_match.group(1) if page_first_match else ""
    if r_date and page_first_date and page_first_date != r_date:
        try:
            target_url = f"https://racing.hkjc.com/zh-hk/local/information/racecard?racedate={r_date}"
            safe_goto(page, target_url, wait_table_ms=10000)
            html2 = page.content()
            if r_date in (page.url + "\n" + html2):
                html = html2
                soup = BeautifulSoup(html, "html.parser")
                full_text = soup.get_text(" ", strip=True)
                combined = page.url + "\n" + html
        except Exception:
            pass

    course_match = None
    race_nos = []
    if r_date:
        d_esc = re.escape(r_date)
        course_match = re.search(
            rf"racedate={d_esc}[^\"'<>\s]{{0,120}}?Racecourse=(ST|HV)\b",
            combined,
            re.I,
        ) or re.search(
            rf"Racecourse=(ST|HV)[^\"'<>\s]{{0,120}}?racedate={d_esc}\b",
            combined,
            re.I,
        )
        race_nos = [
            int(x)
            for x in re.findall(
                rf"racedate={d_esc}[^\"'<>\s]{{0,120}}?RaceNo=(\d+)",
                combined,
                re.I,
            )
        ]
    if not course_match:
        course_match = re.search(r"Racecourse=(ST|HV)\b", combined, re.I)
    if not race_nos:
        race_nos = [int(x) for x in re.findall(r"RaceNo=(\d+)", combined)]

    default_course = sheet_today_info[0] if (sheet_today_info and r_date == today_slash) else "ST"
    default_max_race = sheet_today_info[1] if (sheet_today_info and r_date == today_slash) else 10

    r_course = os.environ.get("RACECOURSE", "").strip().upper() or (
        course_match.group(1).upper() if course_match else default_course
    )
    max_race = max(race_nos) if race_nos else default_max_race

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


def scrape_race_odds_snapshot(
    page,
    race_date: str,
    racecourse: str,
    race_no: int,
    r1_dt=None,
    prev_win_map: dict = None,
    open_win_map: dict = None,
    uid_suffix: str = "LATEST",
):
    """
    開啟 https://bet.hkjc.com/ch/racing/wpq/{YYYY-MM-DD}/{ST|HV}/{RaceNo}
    透過攔截 GraphQL JSON（輔以 wp 頁面與 DOM 備援）一次取得：
    獨贏 (WIN)、位置 (PLA)、連贏 (QIN)、位置Q (QPL) 完整賠率與落飛異動（同時對比開盤基準與上一輪快照）。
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
    odds_uid = f"{yyyymmdd}_R{race_no}_{uid_suffix}"
    capture_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    mins_to_r1 = int(round((r1_dt - now_hkt).total_seconds() / 60.0)) if r1_dt else ""

    # 1. 獨贏 & 位置格式化
    sorted_horses = sorted(set(win_map.keys()) | set(pla_map.keys()), key=int)
    win_str = " | ".join(f"{h}:{_format_odds_val(win_map[h])}" for h in sorted_horses if h in win_map)
    pla_str = " | ".join(f"{h}:{_format_odds_val(pla_map[h])}" for h in sorted_horses if h in pla_map)

    # 2. 前 3 熱門（獨贏）
    top3_win = sorted(win_map.items(), key=lambda kv: kv[1])[:3]
    top3_str = " / ".join(f"{h}號({_format_odds_val(v)}倍)" for h, v in top3_win) if top3_win else ""

    # 3. 熱門變動與落飛提示（同時對比「開盤基準 OPEN」累積落飛與「上輪 PREV」臨場急落，避免單筆覆寫洗掉落飛紀錄）
    steam_alerts = []
    baseline_map = open_win_map or prev_win_map
    if win_map and (open_win_map or prev_win_map):
        for h in sorted(win_map.keys(), key=int):
            new_v = win_map[h]
            open_v = (open_win_map or {}).get(h)
            prev_v = (prev_win_map or {}).get(h)

            pct_open = ((new_v - open_v) / open_v * 100.0) if (open_v and open_v > 0) else 0.0
            pct_prev = ((new_v - prev_v) / prev_v * 100.0) if (prev_v and prev_v > 0) else 0.0

            if (pct_open <= -20.0 and new_v <= 35.0) or (pct_open <= -25.0 and new_v > 35.0):
                steam_alerts.append(
                    f"🔥累積落飛:{h}號(開盤{_format_odds_val(open_v)}→{_format_odds_val(new_v)}, {int(round(pct_open))}%)"
                )
            elif (pct_prev <= -16.0 and new_v <= 30.0) or (pct_prev <= -20.0 and new_v > 30.0):
                steam_alerts.append(
                    f"⚡臨場急落:{h}號(上輪{_format_odds_val(prev_v)}→{_format_odds_val(new_v)}, {int(round(pct_prev))}%)"
                )
            elif pct_open >= 28.0 and (open_v or 99) <= 18.0:
                steam_alerts.append(
                    f"⬆️回飛:{h}號(開盤{_format_odds_val(open_v)}→{_format_odds_val(new_v)}, +{int(round(pct_open))}%)"
                )

    steam_str = (
        " | ".join(steam_alerts)
        if steam_alerts
        else ("開盤基準快照" if not baseline_map else "賠率平穩(對比開盤無顯著異動)")
    )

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


def merge_closing_odds_row(new_row: list | None, prev_row: list | None) -> list | None:
    """若新抓快照因該場剛關盤／完賽而缺少 QIN/QPL 或 WIN/PLA，保留上一輪終盤非空彩池矩陣，防止洗空回測與前端實賠。"""
    if not new_row:
        return None
    merged = list(new_row)
    if not prev_row:
        return merged
    # 欄位索引：6=WIN, 7=PLA, 8=前3熱門, 9=落飛提示, 10=QIN_TOP15, 11=QIN_ALL, 12=QPL_TOP15, 13=QPL_ALL
    for idx in (6, 7, 8, 9, 10, 11, 12, 13):
        if idx < len(merged) and idx < len(prev_row):
            if not str(merged[idx]).strip() and str(prev_row[idx]).strip():
                merged[idx] = prev_row[idx]
    return merged


def capture_all_races_odds(ss, page, race_date: str, racecourse: str, max_race: int, r1_dt=None):
    """批量抓取整日所有場次的 獨贏、位置、連贏、位置Q 賠率，每場同時保留 OPEN 開盤基準列與 LATEST 最新快照列。"""
    ws_odds = ss.worksheet("賠率走勢與彩池快照")
    existing = ws_odds.get_all_values()[1:]

    open_by_race = {}  # rno -> (ts, win_map, has_open_uid)
    prev_by_race = {}  # rno -> (ts, win_map)
    prev_row_by_race = {}  # rno -> latest full row list
    for r in existing:
        if len(r) >= 7 and str(r[1]).strip() == race_date:
            try:
                rno = int(r[2])
            except (ValueError, TypeError):
                continue
            uid = str(r[0]).strip()
            ts = str(r[4]).strip()
            w_map = parse_win_map_from_cell(r[6])
            if not w_map:
                continue
            if uid.endswith("_OPEN"):
                open_by_race[rno] = (ts, w_map, True)
            elif rno not in open_by_race or (not open_by_race[rno][2] and ts < open_by_race[rno][0]):
                open_by_race[rno] = (ts, w_map, False)
            if rno not in prev_by_race or ts >= prev_by_race[rno][0]:
                prev_by_race[rno] = (ts, w_map)
                prev_row_by_race[rno] = list(r)

    new_rows = []
    for r_no in range(1, max_race + 1):
        open_info = open_by_race.get(r_no)
        open_map = open_info[1] if open_info else None
        prev_map = prev_by_race[r_no][1] if r_no in prev_by_race else None

        if not open_info:
            # 首次抓到該場賠率：建立鎖定不覆寫的 OPEN 開盤基準列，並同步建立 LATEST 列
            row_open = scrape_race_odds_snapshot(
                page, race_date, racecourse, r_no, r1_dt, prev_win_map=None, open_win_map=None, uid_suffix="OPEN"
            )
            if row_open:
                new_rows.append(row_open)
                row_latest = list(row_open)
                yyyymmdd = race_date.replace("/", "").replace("-", "")
                row_latest[0] = f"{yyyymmdd}_R{r_no}_LATEST"
                new_rows.append(row_latest)
        else:
            # 若舊資料只有單筆（未有 _OPEN 標記），先將最早一筆升級鎖存為 _OPEN
            if not open_info[2]:
                for r in existing:
                    if len(r) >= 7 and str(r[1]).strip() == race_date and str(r[2]).strip() == str(r_no):
                        saved_open = list(r[:len(SCHEMAS["賠率走勢與彩池快照"])])
                        while len(saved_open) < len(SCHEMAS["賠率走勢與彩池快照"]):
                            saved_open.append("")
                        yyyymmdd = race_date.replace("/", "").replace("-", "")
                        saved_open[0] = f"{yyyymmdd}_R{r_no}_OPEN"
                        new_rows.append(saved_open)
                        break
            row_latest = scrape_race_odds_snapshot(
                page,
                race_date,
                racecourse,
                r_no,
                r1_dt,
                prev_win_map=prev_map,
                open_win_map=open_map,
                uid_suffix="LATEST",
            )
            row_latest = merge_closing_odds_row(row_latest, prev_row_by_race.get(r_no))
            if row_latest:
                new_rows.append(row_latest)

    if new_rows:
        # 依 odds_uid (col 0) upsert：保留每場 OPEN 開盤基準 + LATEST 最新快照，並以 preserve_nonempty 保護終盤 QIN/QPL 矩陣
        upsert_sheet_rows(ws_odds, 0, new_rows, sort_fn=odds_sort_key, preserve_nonempty=True)
        print(f"彩池賠率快照更新完成：寫入 {len(new_rows)} 列（保留每場 OPEN 開盤基準 + LATEST 最新異動對比）。")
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

    # 逐個分頁點擊並即時收集每次 DOM 快照，避免 SPA 切換分頁卸載舊表格導致分段時間空白
    html_snapshots = [page.content()]
    for tab_txt in ("跑道標準時間", "班次紀錄時間", "參考分段時間"):
        try:
            loc = page.locator(f"text={tab_txt}").first
            if loc.is_visible(timeout=1200):
                loc.click()
                page.wait_for_timeout(900)
                html_snapshots.append(page.content())
        except Exception:
            pass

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

    class_cols = ["分級賽", "第一班", "第二班", "第三班", "第四班", "第五班", "新馬賽"]

    for snap_html in html_snapshots:
        soup = BeautifulSoup(snap_html, "html.parser")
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
                            if is_record and not rec["rec_time"]:
                                rec["rec_time"] = val
                            elif not is_record and not rec["std_time"]:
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
            has_400_hdr = any(("400米" in h or "最後400" in h) for h in hdrs)
            has_std_hdr = any(("標準時間" in h or "參考時間" in h) for h in hdrs)
            if not (has_400_hdr and has_std_hdr):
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
                if paired:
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


def enrich_course_standards_from_runs(ctime_rows: list, runs_vals: list) -> tuple[list, int]:
    """若官方頁未公開參考分段（導致 K:標準末400秒數 空白），自動以《歷季賽績庫》同馬場同途程同班次好地前3名中位數回填。"""
    if not ctime_rows or len(runs_vals) < 2:
        return ctime_rows, 0

    buckets = {}
    for r in runs_vals[1:]:
        if len(r) < 24:
            continue
        plc_digits = re.sub(r"[^\d]", "", str(r[7]))
        if not plc_digits or int(plc_digits) > 3:
            continue
        going = str(r[10]).strip()
        if going and not any(g in going for g in ("好地", "好至快", "正常")):
            continue
        trk_raw = str(r[8])
        if "全天候" in trk_raw or "泥" in trk_raw:
            trk_name = "沙田全天候跑道"
        elif "跑馬地" in trk_raw or "谷" in trk_raw:
            trk_name = "跑馬地草地跑道"
        else:
            trk_name = "沙田草地跑道"
        dist = str(r[9]).strip()
        cls = normalize_class_label(str(r[11]).strip())
        try:
            l400 = float(str(r[23]).strip())
        except ValueError:
            continue
        if dist.isdigit() and 20.5 <= l400 <= 26.8:
            buckets.setdefault((trk_name, int(dist), cls), []).append(l400)

    filled = 0
    for row in ctime_rows:
        while len(row) < 13:
            row.append("")
        if not str(row[10]).strip():
            key = (str(row[1]).strip(), parse_int(row[2]), str(row[3]).strip())
            samples = sorted(buckets.get(key, []))
            if len(samples) >= 3:
                mid = len(samples) // 2
                med_val = samples[mid] if len(samples) % 2 == 1 else (samples[mid - 1] + samples[mid]) / 2.0
                row[10] = f"{med_val:.2f}"
                if not str(row[11]).strip():
                    row[11] = f"好地三甲實戰中位數(n={len(samples)})"
                filled += 1
    return ctime_rows, filled


# ==========================================
# 3. 天氣與風向風速監測模組 (WindTracker)
# ==========================================

def scrape_windtracker_snapshot(
    page, race_date: str, racecourse: str, r1_dt=None, card_hints: dict = None
) -> list:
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
    card_hints = card_hints or {}

    now_hkt = datetime.now(HKT)
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    weather_uid = f"{yyyymmdd}_{now_hkt.strftime('%H%M')}_{racecourse}"
    capture_str = now_hkt.strftime("%Y-%m-%d %H:%M")

    mins_to_r1 = int(round((r1_dt - now_hkt).total_seconds() / 60.0)) if r1_dt else ""

    m_upd = re.search(r"最後更新\s*[：:]\s*([^\n]+)", raw_text)
    official_upd = m_upd.group(1).strip() if m_upd else ""

    # 支援混跑日同時擷取「草地移欄（含向後移欄）」與「全天候跑道」雙軌資訊
    rail_tokens = []
    turf_detail = extract_track_detail(flat_text, racecourse=racecourse, prefer_turf=True)
    if not turf_detail and card_hints.get("turf_rail"):
        turf_detail = card_hints["turf_rail"]
    if turf_detail:
        rail_tokens.append(turf_detail)
    if "全天候跑道" in flat_text or card_hints.get("has_awt"):
        rail_tokens.append("全天候跑道")
    rail_info = " + ".join(rail_tokens)

    turf_going = card_hints.get("turf_going") or "--"
    awt_going = card_hints.get("awt_going") or "--"
    penetrometer, moisture = "--", "--"

    m_turf = re.search(
        r"草地(?:(?!全天候).){0,100}?(?:場地狀況|場地|掛牌)\s*[：:]?\s*(好至快地|快地|好地|好至黏地|黏地|軟地|重地)",
        flat_text,
    )
    if m_turf:
        turf_going = m_turf.group(1)

    m_awt = re.search(
        r"全天候跑道.{0,80}?(?:場地狀況|場地|掛牌)\s*[：:]?\s*(好地|濕慢|濕快|正常|慢地)",
        flat_text,
    )
    if m_awt:
        awt_going = m_awt.group(1)

    # 若排位頁面無混跑而只有單一場地掛牌字樣，補齊草地掛牌
    if turf_going == "--" and turf_detail:
        m_any_going = re.search(r"場地狀況\s*[：:]?\s*(好至快地|快地|好地|好至黏地|黏地|軟地)", flat_text)
        if m_any_going:
            turf_going = m_any_going.group(1)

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

    dir_pattern = re.compile(
        r"(東北偏東|東北偏北|東南偏東|東南偏南|西南偏西|西南偏南|西北偏西|西北偏北|東北|東南|西南|西北|東風|南風|西風|北風|偏東|偏南|偏西|偏北)"
    )
    # 關鍵修復：嚴格排除網頁底部的靜態「風力等級圖例」（如「強風: 41 - 62 公里/小時」），防止永遠誤報 41/62 km/h 假強風
    legend_range_re = re.compile(r"\b\d{1,3}\s*[-–—~至]\s*\d{1,3}\s*(?:km/h|公里)", re.I)
    legend_kw = ("風力等級", "圖例", "烈風", "暴風", "颶風", "清勁", "和緩", "輕微", "無風", "蒲福")

    for i, ln in enumerate(lines):
        if legend_range_re.search(ln) or any(kw in ln for kw in legend_kw):
            continue
        if ("km/h" in ln.lower() or "公里" in ln) and len(ln) < 48:
            window_lines = [
                w_ln for w_ln in lines[max(0, i - 1):min(len(lines), i + 3)]
                if not legend_range_re.search(w_ln) and not any(kw in w_ln for kw in legend_kw)
            ]
            window = " ".join(window_lines)
            if not window or re.search(r"\b41\b.*\b62\b", window):
                continue

            m_d = dir_pattern.search(window)
            d_txt = m_d.group(1) if m_d else ""
            if d_txt and not main_dir:
                main_dir = d_txt

            # 只從當前測風讀數行或緊鄰陣風行提取真實風速
            spd_matches = [
                int(x) for x in re.findall(r"(\d{1,3})\s*(?:km/h|公里)", window, flags=re.I)
            ]
            if not spd_matches:
                continue
            spd = spd_matches[0]
            gst = spd_matches[1] if len(spd_matches) > 1 else None
            if 0 < spd <= 130:
                speeds.append(spd)
            if gst is not None and spd <= gst <= 180:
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
        straight_wind = f"{main_dir} (賽前測風儀未開)"

    if max_spd >= 25 or max_gst >= 40:
        wind_grade = "強風/清勁(顯著影響步速與遮擋)"
    elif max_spd >= 15 or max_gst >= 25:
        wind_grade = "和緩至清勁風(留意直路風向)"
    else:
        wind_grade = "微風/未開測(風阻影響輕微)"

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
        " | ".join(sector_details[:6]) if sector_details else "尚未有實測分點讀數",
        "｜".join(notes_parts)
    ]


# ==========================================
# 4. 排位、PDF、晨操、試閘、賽績與競賽事件模組
# ==========================================

def extract_track_detail(text: str, racecourse: str = "", prefer_turf: bool = False) -> str:
    """提取完整跑道與移欄資訊（支援逗號分隔、NA/NB 短直路及保留『向後移欄』字樣）。"""
    s = str(text or "")
    if not prefer_turf and "全天候跑道" in s and "草地" not in s:
        return "全天候跑道"

    m = re.search(
        r'草\s*地\s*[,，\-－–]?\s*["「『“\']?\s*(N?[ABC](?:\+[23])?)\s*["」』”\']?\s*(?:賽\s*道)?'
        r'(?:\s*[,，\-－–(（]?\s*(向後移欄)\s*[)）]?)?',
        s,
        flags=re.I,
    )
    if m:
        rail = m.group(1).upper().replace(" ", "")
        wb = bool(m.group(2)) or ("向後移欄" in s) or (
            racecourse.upper() == "HV" and rail in ("B", "B+2", "B+3", "C", "C+3")
        )
        suffix = "-向後移欄" if wb else ""
        return f'草地"{rail}"賽道{suffix}'

    if not prefer_turf and "全天候跑道" in s:
        return "全天候跑道"
    return ""


def normalize_record_format(rec_str: str) -> str:
    """將 4 段式 '3-3-7-53' 或含空格 '48 (3-4-5-2-34)' 統一正規化為無空格 '總(冠-亞-季-...)' 格式。"""
    s = re.sub(r"\s+", "", str(rec_str or "")).strip()
    if not s:
        return ""
    if re.match(r"^\d+\(\d+(?:-\d+){2,4}\)$", s):
        return s
    m4 = re.match(r"^(\d+)-(\d+)-(\d+)-(\d+)$", s)
    if m4:
        w, p2, p3, tot = (int(m4.group(i)) for i in range(1, 5))
        if tot >= (w + p2 + p3):
            return f"{tot}({w}-{p2}-{p3}-0-{tot - w - p2 - p3})"
    return s


def compute_fallback_records_from_runs(runs: list, latest_season: str = "") -> dict:
    """當排位 PDF 未提供（如賽後入庫或初建檔）時，由歷季賽績列自動統計統一格式的戰績，避免 P-W 欄留空。"""
    def fmt_bucket(items: list) -> str:
        if not items:
            return "0(0-0-0-0-0)"
        w = p2 = p3 = p4 = 0
        for r in items:
            plc = parse_int(re.sub(r"[^\d]", "", str(r[7])))
            if plc == 1:
                w += 1
            elif plc == 2:
                p2 += 1
            elif plc == 3:
                p3 += 1
            elif plc == 4:
                p4 += 1
        tot = len(items)
        unp = max(0, tot - w - p2 - p3 - p4)
        return f"{tot}({w}-{p2}-{p3}-{p4}-{unp})"

    valid_runs = [r for r in runs if len(r) >= 12 and parse_int(re.sub(r"[^\d]", "", str(r[7])))]
    if not valid_runs:
        return {}

    season_tag = latest_season or str(valid_runs[0][4]).strip()
    return {
        "hk_total": fmt_bucket(valid_runs),
        "season_rec": fmt_bucket([r for r in valid_runs if str(r[4]).strip() == season_tag]),
        "st_rec": fmt_bucket([r for r in valid_runs if "田" in str(r[8]) and "全天候" not in str(r[8]) and "泥" not in str(r[8])]),
        "hv_rec": fmt_bucket([r for r in valid_runs if "谷" in str(r[8]) or "跑馬地" in str(r[8])]),
        "awt_rec": fmt_bucket([r for r in valid_runs if "全天候" in str(r[8]) or "泥" in str(r[8])]),
        "gf_rec": fmt_bucket([r for r in valid_runs if "快" in str(r[10])]),
        "g_rec": fmt_bucket([r for r in valid_runs if str(r[10]).strip() in ("好", "好地", "正常")]),
        "gy_rec": fmt_bucket([r for r in valid_runs if "黏" in str(r[10])]),
        "s_rec": fmt_bucket([r for r in valid_runs if "軟" in str(r[10]) or "爛" in str(r[10]) or "重" in str(r[10])]),
    }


def parse_starter_pdf_structured(
    session: requests.Session, race_date: str, race_no: int, runners: list, racecourse: str = ""
):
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

        header_zone = clean_text[:650]
        m_cls = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_zone)
        if m_cls:
            race_meta["race_class"] = m_cls.group(1)
        m_dist = re.search(r"(\d{3,4})\s*米", header_zone)
        if m_dist:
            race_meta["distance"] = int(m_dist.group(1))
        race_meta["course_detail"] = extract_track_detail(header_zone, racecourse=racecourse)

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

        # 修復 PDF 雙位數出賽括號前空格（如 '48 (3-4-5-2-34)' 被舊正則截成 '48'）
        def extract_rec(text: str, label_pattern: str) -> str:
            m = re.search(
                rf"{label_pattern}\s*[：:]\s*(\d+\s*\(\s*\d+(?:-\d+){{2,4}}\s*\)|\d+(?:-\d+){{2,4}}|-)",
                text,
            )
            if not m:
                return ""
            val = re.sub(r"\s+", "", m.group(1))
            return "" if val == "-" else normalize_record_format(val)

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
                "pre_import": extract_rec(flat, r"進口前"),
                "hk_total": extract_rec(flat, r"本會賽績"),
                "season_rec": extract_rec(flat, r"\b\d{2}/\d{2}"),
                "st_rec": extract_rec(flat, r"(?:^|\s)田"),
                "hv_rec": extract_rec(flat, r"(?:^|\s)谷"),
                "awt_rec": extract_rec(flat, r"(?:^|\s)泥"),
                "dist_rec": extract_rec(flat, r"(?:^|\s)同程"),
                "cd_rec": extract_rec(flat, r"同場同程"),
                "class_rec": extract_rec(flat, r"同級別"),
                "jockey_rec": extract_rec(flat, r"(?:^|\s)同騎"),
                "jt_rec": extract_rec(flat, r"同騎練"),
                "gf_rec": extract_rec(flat, r"快地"),
                "g_rec": extract_rec(flat, r"好地"),
                "gy_rec": extract_rec(flat, r"黏地"),
                "s_rec": extract_rec(flat, r"軟/爛地"),
                "fresh_rec": extract_rec(flat, r"久休復出")
            }

        print(f"第 {race_no} 場排位 PDF 解析完成：{len(stats_by_brand)} 駒。")
    except Exception as e:
        print(f"第 {race_no} 場排位 PDF 解析異常: {e}")

    return race_meta, stats_by_brand


def parse_racecard_page(page, url: str, default_course: str, race_no: int):
    safe_goto(page, url, wait_table_ms=10000)
    soup = BeautifulSoup(page.content(), "html.parser")

    full_text = soup.get_text(" ", strip=True)
    m_zone = re.search(rf"第\s*{race_no}\s*場(.{{0,450}})", full_text)
    header_snippet = m_zone.group(1) if m_zone else full_text[:650]

    dist_m = re.search(r"(\d{3,4})\s*米", header_snippet)
    distance = int(dist_m.group(1)) if dist_m else ""

    class_m = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_snippet)
    race_class = class_m.group(1) if class_m else ""

    trk = extract_track_detail(header_snippet, racecourse=default_course)
    course_label = f"{default_course} ({trk})" if trk else default_course

    going_m = re.search(r"場地狀況\s*[：:]?\s*(好至快地|快地|好地|好至黏地|黏地|軟地|重地|濕慢|濕快|正常)", header_snippet)
    going_hint = going_m.group(1) if going_m else ""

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
        "course_detail": trk,
        "going_hint": going_hint,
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

    fb_rec = compute_fallback_records_from_runs(runs, seen_seasons[0] if seen_seasons else "")
    hk_total_pdf = normalize_record_format(pdf_info.get("hk_total", ""))
    hk_total_html = normalize_record_format(
        meta.get("冠-亞-季-總出賽次數*", meta.get("冠-亞-季-總出賽次數", ""))
    )
    hk_total_final = hk_total_pdf if "(" in hk_total_pdf else (hk_total_html or fb_rec.get("hk_total", ""))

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
        pdf_info.get("season_rec") or fb_rec.get("season_rec", ""),
        pdf_info.get("st_rec") or fb_rec.get("st_rec", ""),
        pdf_info.get("hv_rec") or fb_rec.get("hv_rec", ""),
        pdf_info.get("awt_rec") or fb_rec.get("awt_rec", ""),
        pdf_info.get("gf_rec") or fb_rec.get("gf_rec", ""),
        pdf_info.get("g_rec") or fb_rec.get("g_rec", ""),
        pdf_info.get("gy_rec") or fb_rec.get("gy_rec", ""),
        pdf_info.get("s_rec") or fb_rec.get("s_rec", ""),
        pdf_info.get("fresh_rec", ""),
        pdf_info.get("wins_summary", ""),
        display_url,
        now_str
    ]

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

def build_card_track_hints_from_sheet(ws_card, race_date: str, racecourse: str) -> dict:
    """從《當日排位與晨操》擷取當日草地移欄與是否有全天候泥地場次，輔助混跑日 WindTracker 雙軌紀錄。"""
    hints = {"turf_rail": "", "has_awt": False, "turf_going": "", "awt_going": ""}
    for r in ws_card.get_all_values()[1:]:
        if len(r) >= 4 and str(r[1]).strip() == race_date:
            c_txt = str(r[3])
            if "全天候" in c_txt or "泥" in c_txt:
                hints["has_awt"] = True
            else:
                det = extract_track_detail(c_txt, racecourse=racecourse, prefer_turf=True)
                if det and not hints["turf_rail"]:
                    hints["turf_rail"] = det
    return hints


def sync_intraday_completed_races(
    ss, page, session: requests.Session, race_date: str, racecourse: str, max_race: int
):
    """賽中輕量同步：於開賽期間檢查今日剛跑完之場次，即時將賽果、事件與末400m寫入《歷季賽績庫》供雲端場中滾動覆盤使用。"""
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_runs = ss.worksheet("歷季賽績庫")
    date_ymd = race_date.replace("/", "-")

    card_horses_by_rno = {}
    for r in ws_card.get_all_values()[1:]:
        if len(r) >= 10 and str(r[1]).strip() == race_date:
            rno = parse_int(r[2])
            hid = str(r[7]).strip()
            hname = str(r[9]).strip()
            if rno and hid:
                card_horses_by_rno.setdefault(rno, {})[hid] = hname

    if not card_horses_by_rno:
        return

    existing_today_hids = {
        str(r[1]).strip()
        for r in ws_runs.get_all_values()[1:]
        if len(r) >= 8 and str(r[6]).strip() == date_ymd and str(r[7]).strip() != ""
    }

    newly_finished_horses = {}
    for rno in range(1, max_race + 1):
        r_horses = card_horses_by_rno.get(rno, {})
        if not r_horses:
            continue
        # 若該場已有超過半數馬匹入庫，代表已同步過
        already = sum(1 for h in r_horses if h in existing_today_hids)
        if already >= max(3, len(r_horses) // 2):
            continue
        ok, _, _ = parse_single_localresult_page(session, race_date, racecourse, rno)
        if ok:
            newly_finished_horses.update(r_horses)
        else:
            # 場次按順序進行，遇到尚未有賽果場次即可停止探測
            break

    if not newly_finished_horses:
        return

    print(f"[賽中即時入庫] 偵測到 {race_date} 新完場賽事（共 {len(newly_finished_horses)} 駒），同步賽果與分段...")
    raw_runs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(fetch_horse_profile_runs_and_trials, session, hid, hname, {}, 1)
            for hid, hname in sorted(newly_finished_horses.items())
        ]
        for fut in as_completed(futs):
            try:
                _, runs, _ = fut.result()
                raw_runs.extend([r for r in runs if len(r) > 6 and r[6] == date_ymd])
            except Exception:
                pass

    if raw_runs:
        upsert_sheet_rows(ws_runs, 0, raw_runs, sort_fn=runs_sort_key, preserve_nonempty=True)
        backfill_results_and_sectionals(ws_runs, page, session, 1, t0)


def run_weather(
    ss, page, session: requests.Session, race_date: str, racecourse: str, max_race: int, r1_dt=None
):
    """賽日天氣與跑道監測＋即時 WIN/PLA/QIN/QPL 賠率快照＋賽中完場賽果即時入庫"""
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

    ws_card = ss.worksheet("當日排位與晨操")
    card_hints = build_card_track_hints_from_sheet(ws_card, race_date, racecourse)

    ws_weather = ss.worksheet("天氣與跑道監測")
    row = scrape_windtracker_snapshot(page, race_date, racecourse, r1_dt, card_hints=card_hints)
    upsert_sheet_rows_by_composite_key(ws_weather, (1, 2), [row], sort_fn=weather_sort_key, preserve_nonempty=False)
    print(f"天氣與跑道監測覆蓋更新成功：{row[0]} | 草:{row[5]} 泥:{row[6]} | 硬度:{row[7]} | {row[10]}")

    # 同步抓取當下各場 WIN / PLA / QIN / QPL 賠率走勢快照（保留 OPEN + LATEST）
    capture_all_races_odds(ss, page, race_date, racecourse, max_race, r1_dt)

    # 若今日已開跑，順帶將剛跑完場次的賽果與末400m同步入庫，觸發後續雲端場中滾動覆盤
    if race_date == today_str and (not r1_dt or now_hkt >= (r1_dt + timedelta(minutes=12))):
        try:
            sync_intraday_completed_races(ss, page, session, race_date, racecourse, max_race)
        except Exception as e:
            print(f"賽中即時賽果同步略過: {e}")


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
                ctime_rows, filled_cnt = enrich_course_standards_from_runs(ctime_rows, ws_runs.get_all_values())
                safe_write_sheet(ws_ctime, [SCHEMAS["跑道標準與紀錄時間"]] + ctime_rows)
                if filled_cnt:
                    print(f"已由歷季好地實戰中位數補齊 {filled_cnt} 筆標準末400秒數。")
        except Exception as e:
            print(f"更新跑道標準與紀錄時間失敗: {e}")
    elif len(ctime_vals) >= 2 and any(len(r) < 11 or not str(r[10]).strip() for r in ctime_vals[1:]):
        try:
            enriched, filled_cnt = enrich_course_standards_from_runs([list(r) for r in ctime_vals[1:]], ws_runs.get_all_values())
            if filled_cnt > 0:
                safe_write_sheet(ws_ctime, [SCHEMAS["跑道標準與紀錄時間"]] + enriched)
                print(f"已自動補齊既有標準時間表內 {filled_cnt} 筆空白標準末400秒數。")
        except Exception as e:
            print(f"補齊標準末400秒數略過: {e}")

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
    card_hints = {"turf_rail": "", "has_awt": False, "turf_going": "", "awt_going": ""}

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
            session, race_date, r_no, runners, racecourse=racecourse
        )

        race_class = pdf_meta["race_class"] or card_info["race_class"]
        distance = pdf_meta["distance"] or card_info["distance"]
        best_detail = pdf_meta["course_detail"] or card_info.get("course_detail", "")
        course_label = f"{racecourse} ({best_detail})" if best_detail else card_info["course_label"]

        if "全天候" in course_label:
            card_hints["has_awt"] = True
            if card_info.get("going_hint") and not card_hints["awt_going"]:
                card_hints["awt_going"] = card_info["going_hint"]
        else:
            if best_detail and not card_hints["turf_rail"]:
                card_hints["turf_rail"] = best_detail
            if card_info.get("going_hint") and not card_hints["turf_going"]:
                card_hints["turf_going"] = card_info["going_hint"]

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
        w_row = scrape_windtracker_snapshot(page, race_date, racecourse, r1_dt, card_hints=card_hints)
        upsert_sheet_rows_by_composite_key(ws_weather, (1, 2), [w_row], sort_fn=weather_sort_key, preserve_nonempty=False)
    except Exception as e:
        print(f"順帶抓取基準天氣失敗: {e}")

    # 若彩池已開售，順帶抓取最新賠率快照並覆蓋同賽日同場次舊列
    try:
        capture_all_races_odds(ss, page, race_date, racecourse, max_race, r1_dt)
    except Exception as e:
        print(f"順帶抓取基準賠率失敗: {e}")

    print(f"[{round(time.time() - t0, 1)}s] 賽前累積同步全數完成。")


def resolve_postrace_target_dates(
    horses_by_date: dict,
    detected_date: str,
    now_hkt: datetime,
    explicit_race_date: str = "",
    archived_run_counts: dict | None = None,
) -> list[str]:
    """決定賽後入庫目標賽日：支援顯式 RACE_DATE、今/昨常規賽日，以及延遲 2-7 日補跑未完整入庫賽日。"""
    def _norm_slash(s: str) -> str:
        t = str(s or "").strip().replace("-", "/")
        m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", t)
        return f"{int(m.group(1)):04d}/{int(m.group(2)):02d}/{int(m.group(3)):02d}" if m else t

    norm_map = {_norm_slash(k): k for k in horses_by_date.keys() if str(k).strip()}
    today_slash = now_hkt.strftime("%Y/%m/%d")
    yesterday_slash = (now_hkt - timedelta(days=1)).strftime("%Y/%m/%d")
    cutoff_slash = (now_hkt - timedelta(days=7)).strftime("%Y/%m/%d")

    exp_norm = _norm_slash(explicit_race_date)
    if exp_norm and exp_norm in norm_map:
        return [norm_map[exp_norm]]

    recent = [norm_map[d] for d in sorted(norm_map.keys(), reverse=True) if d in (today_slash, yesterday_slash)]
    if recent:
        return recent

    det_norm = _norm_slash(detected_date)
    if det_norm and det_norm in norm_map and det_norm <= today_slash:
        return [norm_map[det_norm]]

    counts_norm = {_norm_slash(k): int(v) for k, v in (archived_run_counts or {}).items() if str(k).strip()}
    past_window = [d for d in sorted(norm_map.keys(), reverse=True) if cutoff_slash <= d <= today_slash]
    unarchived = [
        norm_map[d]
        for d in past_window
        if counts_norm.get(d, 0) < max(20, int(len(horses_by_date.get(norm_map[d], {})) * 0.85))
    ]
    if unarchived:
        return [unarchived[0]]
    return []


def parse_localresult_html_to_runs(
    html: str,
    url: str,
    date_slash: str,
    rc: str = "ST",
    day_cards_by_hid: dict | None = None,
    existing_hids: set | None = None,
    rating_by_hid: dict | None = None,
) -> list:
    """從 HKJC localresults 頁面解析單場完場賽果，補建與馬匹檔案完全同格式之 29 欄歷季賽績列。"""
    m_dt = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$", str(date_slash or "").strip())
    if not m_dt or not html:
        return []
    y, m, d = int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3))
    dt_ymd = f"{y:04d}-{m:02d}-{d:02d}"
    season_str = f"{y % 100:02d}/{(y + 1) % 100:02d}" if m >= 8 else f"{(y - 1) % 100:02d}/{y % 100:02d}"
    s_clean = season_str.replace("/", "")

    soup = BeautifulSoup(html, "html.parser")
    page_txt = soup.get_text(" ", strip=True)
    m_rno = re.search(r"第\s*\d+\s*場\s*[\(（]\s*(\d+)\s*[\)）]", page_txt)
    if not m_rno:
        return []
    season_race_no = int(m_rno.group(1))

    m_going = re.search(r"場地狀況\s*[:：]\s*([^\s|/]+)", page_txt)
    going = m_going.group(1).strip() if m_going else ""

    venue_zh = "跑馬地" if rc == "HV" else "沙田"
    track_from_page = ""
    if re.search(r"賽道\s*[:：]\s*[^|]*全天候", page_txt):
        track_from_page = f"{venue_zh} / 全天候跑道"
    else:
        m_crs = re.search(r'草地\s*[-－]?\s*["“]?([A-C](?:\+2|\+3)?)["”]?\s*賽道', page_txt)
        if m_crs:
            track_from_page = f'{venue_zh} / 草 / "{m_crs.group(1)}"'

    m_dist = re.search(r"\b(\d{4})\s*米", page_txt)
    dist_from_page = int(m_dist.group(1)) if m_dist else ""
    m_cls = re.search(r"(第[一二三四五]班|[一二三]級賽|新馬賽|四歲馬經典賽事系列)", page_txt)
    cls_from_page = m_cls.group(1) if m_cls else ""

    cards_map = day_cards_by_hid or {}
    skip_hids = existing_hids or set()
    ratings_map = rating_by_hid or {}

    rows_out = []
    for tbl in soup.find_all("table"):
        trs = tbl.find_all("tr")
        if not trs:
            continue
        hdrs = [c.get_text(" ", strip=True) for c in trs[0].find_all(["th", "td"])]
        if not ("名次" in hdrs and "馬名" in hdrs and ("騎師" in hdrs or "完成時間" in hdrs)):
            continue

        def _find_col(keywords):
            for idx_h, h in enumerate(hdrs):
                if any(k in h for k in keywords):
                    return idx_h
            return -1

        idx_plc = _find_col(["名次"])
        idx_jck = _find_col(["騎師"])
        idx_awt = _find_col(["實際負磅"])
        idx_dwt = _find_col(["排位體重"])
        idx_drw = _find_col(["檔位"])
        idx_lbw = _find_col(["頭馬距離"])
        idx_pos = _find_col(["沿途走位"])
        idx_tim = _find_col(["完成時間"])
        idx_win = _find_col(["獨贏賠率"])

        for tr in trs[1:]:
            tds_el = tr.find_all("td")
            if not tds_el:
                continue
            a = tr.find("a", href=re.compile(r"horseid=", re.I))
            if not a:
                continue
            m_id = re.search(r"horseid=([A-Z0-9_]+)", a["href"], re.I)
            if not m_id:
                continue
            hid = m_id.group(1).upper()
            if hid in skip_hids:
                continue

            def _cell(i):
                return tds_el[i].get_text(" ", strip=True) if (0 <= i < len(tds_el)) else ""

            placing = _cell(idx_plc).strip()
            if not placing or placing.upper().startswith(("WV", "WX")):
                continue

            brand_no = hid.split("_")[-1]
            name_zh = re.sub(r"\s*\([A-Z]\d{3}\)\s*$", "", a.get_text(" ", strip=True)).strip()
            card = cards_map.get(hid, {})
            run_uid = f"{s_clean}_{season_race_no}_{brand_no}"

            track_final = track_from_page or str(card.get("馬場欄位") or "").strip() or f"{venue_zh} / 草"
            dist_final = parse_int(card.get("途程")) if card.get("途程") else dist_from_page
            cls_final = str(card.get("班次") or "").strip() or cls_from_page
            gear_final = str(card.get("配備") or "").strip()
            rating_val = ratings_map.get(hid, "")

            run_pos_raw = _cell(idx_pos)
            run_pos_str = " ".join(run_pos_raw.split()) if run_pos_raw and run_pos_raw not in ("-", "---") else ""
            fin_time_str = _cell(idx_tim).strip()
            if fin_time_str in ("-", "---"):
                fin_time_str = ""
            win_odds_str = _cell(idx_win).strip()
            if win_odds_str in ("-", "---"):
                win_odds_str = ""

            rows_out.append([
                run_uid, hid, brand_no, name_zh or str(card.get("馬名") or "").strip(), season_str,
                season_race_no, dt_ymd, placing, track_final, dist_final,
                going, cls_final, parse_int(_cell(idx_drw)), rating_val,
                _cell(idx_jck).strip(), _cell(idx_lbw).strip(), win_odds_str, parse_int(_cell(idx_awt)),
                run_pos_str, fin_time_str, time_str_to_seconds(fin_time_str),
                parse_int(_cell(idx_dwt)), gear_final, "", "", "", "", url, ""
            ])
        break

    return rows_out


def fetch_localresults_fallback_runs(
    session: requests.Session,
    date_slash: str,
    day_cards_by_hid: dict,
    existing_hids: set,
    rating_by_hid: dict | None = None,
) -> list:
    """當馬會馬匹檔案尚未更新尾場賽績時，改由 localresults 官網直接補齊缺漏場次。"""
    missing_rnos = sorted({
        int(c["場次"])
        for hid, c in day_cards_by_hid.items()
        if hid not in existing_hids and str(c.get("場次") or "").isdigit()
    })
    if not missing_rnos:
        return []

    rc = "HV" if any("跑馬地" in str(c.get("馬場欄位") or "") for c in day_cards_by_hid.values()) else "ST"
    fallback_rows = []
    seen_hids = set(existing_hids)

    def _fetch_one(r_no: int):
        for try_rc in (rc, "HV" if rc == "ST" else "ST"):
            url = f"https://racing.hkjc.com/zh-hk/local/information/localresults?racedate={date_slash}&Racecourse={try_rc}&RaceNo={r_no}"
            try:
                resp = session.get(url, timeout=15)
                resp.encoding = "utf-8"
                rows = parse_localresult_html_to_runs(
                    resp.text,
                    url,
                    date_slash,
                    rc=try_rc,
                    day_cards_by_hid=day_cards_by_hid,
                    existing_hids=seen_hids,
                    rating_by_hid=rating_by_hid,
                )
                if rows:
                    return r_no, rows
            except Exception as e:
                print(f"localresults 後備抓取 {date_slash} R{r_no} ({try_rc}) 失敗: {e}")
        return r_no, []

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_fetch_one, r_no) for r_no in missing_rnos]
        for fut in as_completed(futs):
            r_no, rows = fut.result()
            if rows:
                print(f"  ↳ localresults 後備補齊 {date_slash} 第 {r_no} 場：新增 {len(rows)} 匹完賽紀錄")
                fallback_rows.extend(rows)

    return fallback_rows


def run_postrace(ss, page, session: requests.Session, detected_date: str):
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("歷季賽績庫")

    now_hkt = datetime.now(HKT)
    today_slash = now_hkt.strftime("%Y/%m/%d")

    card_rows = ws_card.get_all_values()[1:]
    horses_by_date = {}
    cards_by_date = {}
    for r in card_rows:
        if len(r) >= 10 and str(r[1]).strip() and str(r[7]).strip():
            dt_s = str(r[1]).strip()
            hid = str(r[7]).strip().upper()
            horses_by_date.setdefault(dt_s, {})[hid] = r[9].strip()
            cards_by_date.setdefault(dt_s, {})[hid] = {
                "場次": str(r[2]).strip() if len(r) > 2 else "",
                "馬場欄位": str(r[3]).strip() if len(r) > 3 else "",
                "途程": str(r[4]).strip() if len(r) > 4 else "",
                "班次": str(r[5]).strip() if len(r) > 5 else "",
                "馬名": str(r[9]).strip() if len(r) > 9 else "",
                "配備": str(r[14]).strip() if len(r) > 14 else "",
            }

    archived_counts: dict[str, int] = {}
    try:
        for raw_dt in ws_runs.col_values(7)[1:]:
            s_dt = str(raw_dt or "").strip().replace("-", "/")
            if s_dt:
                archived_counts[s_dt] = archived_counts.get(s_dt, 0) + 1
    except Exception:
        archived_counts = {}

    target_dates = resolve_postrace_target_dates(
        horses_by_date=horses_by_date,
        detected_date=detected_date,
        now_hkt=now_hkt,
        explicit_race_date=os.environ.get("RACE_DATE", "").strip(),
        archived_run_counts=archived_counts,
    )

    if not target_dates:
        print(f"今日 ({today_slash}) 無待入庫之完賽排位，略過賽後入庫。")
        return

    for t_date in target_dates:
        day_horses = horses_by_date[t_date]
        day_cards = cards_by_date.get(t_date, {})
        dt_ymd = t_date.replace("/", "-")
        print(f"[{round(time.time() - t0, 1)}s] 賽後入庫：重抓 {t_date} 共 {len(day_horses)} 匹出賽馬最新賽果...")
        new_profiles = []
        raw_runs = []
        rating_by_hid = {}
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
                    if len(prof) > 11 and prof[11] != "":
                        rating_by_hid[hid.upper()] = prof[11]
                    raw_runs.extend(runs)
                except Exception as e:
                    print(f"賽後抓取 {hid} ({hname}) 失敗: {e}")

        existing_hids_on_date = {
            str(r[1]).strip().upper()
            for r in raw_runs
            if len(r) > 6 and str(r[6]).strip().replace("/", "-") == dt_ymd
        }
        missing_cnt = len(set(day_cards.keys()) - existing_hids_on_date)
        if missing_cnt > 0:
            print(f"[{round(time.time() - t0, 1)}s] 馬匹檔案尚缺 {t_date} 共 {missing_cnt} 駒賽績，啟動 localresults 即時後備補齊...")
            fb_runs = fetch_localresults_fallback_runs(
                session=session,
                date_slash=t_date,
                day_cards_by_hid=day_cards,
                existing_hids=existing_hids_on_date,
                rating_by_hid=rating_by_hid,
            )
            raw_runs.extend(fb_runs)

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
        r_date, r_course, max_race, r1_dt = detect_active_meeting(page, ss=ss)
        r1_str = r1_dt.strftime("%H:%M") if r1_dt else "未知"
        print(f"目標賽日: {r_date} | 馬場: {r_course} | 場數: {max_race} | 頭場: {r1_str} | 模式: {mode}")
        if mode == "odds":
            if r_date:
                capture_all_races_odds(ss, page, r_date, r_course, max_race, r1_dt)
        elif mode == "weather":
            if r_date:
                run_weather(ss, page, session, r_date, r_course, max_race, r1_dt)
        elif mode == "postrace":
            run_postrace(ss, page, session, r_date)
        else:
            if r_date:
                run_prerace(ss, page, session, r_date, r_course, max_race, r1_dt)
        browser.close()


if __name__ == "__main__":
    main()

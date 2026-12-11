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
# 每次執行最多補抓幾個缺漏分段時間的歷史賽日（由最新往舊補，防超過 15 分鐘上限）
MAX_SEC_DATES_PER_RUN = int(os.environ.get("MAX_SEC_DATES", "15"))
# 設為 "1" 可強制重抓今日已更新過的馬匹檔案
FORCE_REFRESH = os.environ.get("FORCE_REFRESH", "0") == "1"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

# 正規化 5 表架構（全表皆支援跨賽日安全累積，不刪除歷史馬匹資料）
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
        "末400秒數", "末200秒數", "餘勢加速差", "同場末400排名", "競賽事件/備註"
    ],
    "試閘明細庫": [
        "trial_uid", "horse_id", "烙號", "馬名", "試閘日期",
        "場地與跑道", "試閘詳情(組別/騎師/途程/時間)", "配備", "資料來源"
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
    """
    防誤刪寫入引擎（嚴禁先 ws.clear()）：
    1. 先擴充足夠列數／欄數
    2. 分批覆寫新資料（每批最多 2000 列，防超時或封包過大）
    3. 全部寫入成功後，才清除下方多餘的舊尾列與右側多餘舊欄
    """
    if not rows:
        return

    new_row_cnt = len(rows)
    new_col_cnt = len(rows[0])

    old_row_cnt = ws.row_count
    old_col_cnt = ws.col_count
    if old_row_cnt < new_row_cnt or old_col_cnt < new_col_cnt:
        ws.resize(rows=max(old_row_cnt, new_row_cnt + 200), cols=max(old_col_cnt, new_col_cnt))

    # 分批寫入
    for start in range(0, new_row_cnt, chunk_size):
        batch = rows[start:start + chunk_size]
        end_row = start + len(batch)
        start_a1 = rowcol_to_a1(start + 1, 1)
        end_a1 = rowcol_to_a1(end_row, new_col_cnt)
        ws.update(values=batch, range_name=f"{start_a1}:{end_a1}")

    # 只清除新資料範圍以外的殘留舊格，絕不先清後寫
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
    """
    欄位名稱自動遷移：當工作表結構升級（新增／移動／刪減欄位）時，
    依照舊表頭名稱把所有已累積的舊資料搬到對應新欄位，確保舊馬資料零錯位、零遺失。
    """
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
        # 若舊表「當日排位與晨操」尚未有 card_uid，自動依 賽日/場次/烙號 補生主鍵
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
    safe_goto(page, "https://racing.hkjc.com/zh-hk/local/information/racecard", wait_table_ms=12000)
    html = page.content()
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
    return r_date, r_course, max_race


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
    """
    修復特別因素／獸醫摘要空白問題：
    改由每列的 horseid 超連結、馬名、或馬匹編號三重匹配，並聚合同一匹馬的多筆紀錄。
    回傳 {horse_id: 摘要文字}
    """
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
                        parse_int(tds[16]), tds[17], "", "", "", "", ""
                    ])
            break

    trials = fetch_horse_trials(session, horse_id, name_zh, limit=8)
    return profile, runs, trials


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
    """
    安全累積合併引擎：
    - 保留所有未在本次更新清單中的現有馬匹／往績資料（永不刪除）
    - preserve_nonempty=True：更新既有馬匹時，若新值為空則保留原非空資料，防止一級賽或延遲 PDF 洗白舊資料
    - 使用 safe_write_sheet 寫入，避免 API 閃斷清表
    """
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


def replace_racedate_and_accumulate(ws, race_date: str, new_entries: list):
    """
    「當日排位與晨操」跨賽日累積引擎：
    - 保留所有過去賽日的歷史排位與晨操紀錄（不刪除）
    - 僅替換本次 `race_date` 的紀錄（確保同日重跑能剔除最新退賽馬並重算實質檔位）
    - 按「賽日降冪、場次升冪、馬號升冪」排序，確保最新賽日永遠在最上方
    """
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
        # 保留所有非今日賽日的歷史紀錄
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


def backfill_missing_sectionals(ws_runs, page, max_dates: int, t0: float):
    """由最新賽日往回批量補齊缺漏的末段時間，永遠保留已存數據"""
    latest_runs_vals = ws_runs.get_all_values()
    if len(latest_runs_vals) < 2:
        return

    missing_dates = sorted(
        {
            r[6] for r in latest_runs_vals[1:]
            if len(r) >= 27 and r[6] and "-" in r[6] and not str(r[23]).strip()
        },
        reverse=True
    )[:max_dates]

    if not missing_dates:
        return

    print(f"[{round(time.time() - t0, 1)}s] 補齊最新 {len(missing_dates)} 個賽日的末段時間...")
    sec_by_date = {}
    for d_ymd in missing_dates:
        sec_by_date[d_ymd] = fetch_sectionals_by_date(page, d_ymd)

    updated_all_runs = []
    filled_cnt = 0
    for r in latest_runs_vals[1:]:
        if not any(str(c).strip() for c in r):
            continue
        row = list(r[:28])
        while len(row) < 28:
            row.append("")
        if not str(row[23]).strip() and row[6] in sec_by_date:
            sec_info = sec_by_date[row[6]].get(row[1])
            if sec_info:
                row[23], row[24], row[25], row[26] = sec_info
                filled_cnt += 1
        updated_all_runs.append(row)

    updated_all_runs.sort(key=runs_sort_key)
    safe_write_sheet(ws_runs, [SCHEMAS["歷季賽績庫"]] + updated_all_runs)
    print(f"[{round(time.time() - t0, 1)}s] 本次補齊 {filled_cnt} 筆末段秒數。")


def run_prerace(ss, page, session: requests.Session, race_date: str, racecourse: str, max_race: int):
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("歷季賽績庫")
    ws_trials = ss.worksheet("試閘明細庫")

    # 讀取今日已更新的馬匹（開賽前微調退賽時免重複抓同一日已同步馬匹，節省時間）
    today_hkt = datetime.now(HKT).strftime("%Y-%m-%d")
    updated_today = set()
    if not FORCE_REFRESH:
        for r in ws_horse.get_all_values()[1:]:
            if len(r) >= 27 and r[26].startswith(today_hkt) and str(r[2]).strip() != str(r[1]).strip():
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
        print(f"[{round(time.time() - t0, 1)}s] 今日出賽馬均已同步過，直接進入分段補齊。")

    backfill_missing_sectionals(ws_runs, page, MAX_SEC_DATES_PER_RUN, t0)
    print(f"[{round(time.time() - t0, 1)}s] 賽前累積同步全數完成。")


def run_postrace(ss, page, session: requests.Session, race_date: str):
    """
    修復賽後自動入庫：
    1. 從「當日排位與晨操」找出該賽日所有出賽馬
    2. 重新抓取其馬匹檔案與剛完賽的新增賽績寫入「歷季賽績庫」（不刪除舊馬、不洗白舊欄）
    3. 立即補齊該賽日全場末段時間與餘勢加速差
    """
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("歷季賽績庫")

    day_horses = {}
    for r in ws_card.get_all_values()[1:]:
        if len(r) >= 10 and str(r[1]).strip() == race_date and str(r[7]).strip():
            day_horses[r[7].strip()] = r[9].strip()

    if day_horses:
        print(f"[{round(time.time() - t0, 1)}s] 賽後入庫：重抓 {race_date} 共 {len(day_horses)} 匹出賽馬最新賽果...")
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

    # 立即補齊今日與其餘缺漏賽日的分段時間
    backfill_missing_sectionals(ws_runs, page, MAX_SEC_DATES_PER_RUN, t0)
    print(f"[{round(time.time() - t0, 1)}s] {race_date} 賽後入庫與分段補齊完成。")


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
        r_date, r_course, max_race = detect_active_meeting(page)
        print(f"目標賽日: {r_date} | 馬場: {r_course} | 場數: {max_race} | 模式: {mode}")
        if r_date:
            if mode == "postrace":
                run_postrace(ss, page, session, r_date)
            else:
                run_prerace(ss, page, session, r_date, r_course, max_race)
        browser.close()


if __name__ == "__main__":
    main()

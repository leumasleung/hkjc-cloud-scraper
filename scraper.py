from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
import os
import re
import time
from datetime import datetime, timezone, timedelta

import google.auth
import gspread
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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

SCHEMAS = {
    "馬匹檔案": [
        "horse_id", "烙號", "馬名", "英文名", "進口類別(PP/PPG)", "出生地/馬齡",
        "性別毛色", "父系", "母系", "外祖父", "練馬師", "現時評分", "季初評分",
        "進口前賽績", "本會總賽績", "本季賽績", "沙田戰績", "谷草戰績", "泥地戰績",
        "馬匹URL", "更新時間"
    ],
    "歷季賽績庫": [
        "run_uid", "horse_id", "烙號", "馬名", "馬季", "場次", "日期", "名次",
        "馬場跑道", "途程", "掛牌", "班次", "檔位", "評分", "騎師", "頭馬距離",
        "獨贏賠率", "實際負磅", "沿途走位", "完成時間", "完賽秒數", "排位體重", "配備",
        "末400秒數", "末200秒數", "餘勢加速差", "同場末400排名", "競賽事件/備註"
    ],
    "當日排位與晨操": [
        "賽日", "場次", "馬場欄位", "途程", "班次", "馬號", "烙號", "馬名",
        "原排檔", "實質檔位", "負磅", "騎師", "練馬師", "配備",
        "晨操14日快操", "騎師親試", "特別因素", "獸醫摘要",
        "同程戰績", "同場同程戰績", "同級別戰績", "同騎戰績", "同騎練戰績",
        "快地戰績", "好地戰績", "黏地戰績", "軟爛地戰績", "久休復出戰績",
        "頭馬摘要(Wins)", "近期試閘摘要", "馬匹URL"
    ],
    "試閘明細庫": [
        "trial_uid", "horse_id", "烙號", "馬名", "試閘日期",
        "場地與途程", "騎師", "試閘走勢與評語", "資料來源"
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


def connect_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds, _ = google.auth.default(scopes=scopes)
    gc = gspread.authorize(creds)
    ss = gc.open_by_key(os.environ["GOOGLE_SHEET_ID"].strip())

    existing_titles = {ws.title: ws for ws in ss.worksheets()}

    # 無縫將舊工作表「近6場往績」更名為「歷季賽績庫」，保留原有數據不丟失
    if "歷季賽績庫" not in existing_titles and "近6場往績" in existing_titles:
        ws_old = existing_titles.pop("近6場往績")
        ws_old.update_title("歷季賽績庫")
        existing_titles["歷季賽績庫"] = ws_old
        print("已自動將工作表「近6場往績」升級更名為「歷季賽績庫」。")

    for title, headers in SCHEMAS.items():
        if title not in existing_titles:
            ws = ss.add_worksheet(title=title, rows=2000, cols=len(headers))
            ws.update(values=[headers], range_name="A1")
        else:
            ws = existing_titles[title]
            if ws.col_count < len(headers):
                ws.resize(rows=max(ws.row_count, 1000), cols=len(headers))
            if ws.row_values(1) != headers:
                ws.update(values=[headers], range_name="A1")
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


def parse_starter_pdf_structured(session: requests.Session, race_date: str, race_no: int, runners: list):
    """
    下載並將排位 PDF 拆解為獨立結構化欄位（不再塞進單一長文字）：
    回傳 (race_meta_dict, stats_by_brand_dict, pdf_trial_rows_list)
    """
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    pdf_url = f"https://racing.hkjc.com/racing/content/PDF/RaceCard/{yyyymmdd}_starter_r{race_no}_chi.pdf"
    race_meta = {"race_class": "", "distance": "", "course_detail": ""}
    stats_by_brand = {}
    pdf_trials = []

    try:
        resp = session.get(pdf_url, timeout=15)
        if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
            print(f"第 {race_no} 場排位 PDF 尚未發布或不可用 ({resp.status_code})")
            return race_meta, stats_by_brand, pdf_trials

        reader = PdfReader(BytesIO(resp.content))
        raw_text = "\n".join(p.extract_text() or "" for p in reader.pages)
        clean_text = re.sub(r"[ \t]+", " ", raw_text)

        # 從 PDF 首頁頁首精準提取該場班次、途程與跑道欄位（避開網頁橫幅干擾）
        header_zone = clean_text[:450]
        m_cls = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_zone)
        if m_cls:
            race_meta["race_class"] = m_cls.group(1)
        m_dist = re.search(r"(\d{3,4})\s*米", header_zone)
        if m_dist:
            race_meta["distance"] = int(m_dist.group(1))
        m_trk = re.search(r'(草地\s*[-－–]?\s*["「『“][^"」』”]+["」』”]\s*賽道|全天候跑道)', header_zone)
        if m_trk:
            race_meta["course_detail"] = m_trk.group(1)

        anchors = []
        runner_by_brand = {}
        for it in runners:
            bno = it["brand_no"]
            hname = it["horse_name"]
            runner_by_brand[bno] = it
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
            block = clean_text[start_pos:end_pos].strip()
            flat = re.sub(r"\s+", " ", block)
            it = runner_by_brand[bno]

            # 1. 解析英文名、毛色性別、母系、頭馬摘要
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

            # 2. 拆解所有分項戰績至獨立鍵值
            rec = {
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
                "fresh_rec": extract_kv(flat, r"久休復出\s*[：:]\s*([^\s]+)"),
                "trial_summary": ""
            }

            # 3. 從 PDF 段落中抽取試閘明細行
            trial_snippets = []
            for ln in block.splitlines():
                ln_s = ln.strip()
                if "試閘" in ln_s or re.search(r"\bBt\b", ln_s):
                    trial_snippets.append(ln_s)
                    m_dt = re.search(r"(\d{2}/\d{2}/\d{2,4})", ln_s)
                    t_date = m_dt.group(1) if m_dt else race_date
                    m_d = re.search(r"(\d{3,4}\s*米|\d{3,4})", ln_s)
                    t_dist = m_d.group(1) if m_d else ""
                    t_uid = f"PDF_{bno}_{t_date}_{len(trial_snippets)}"
                    pdf_trials.append([
                        t_uid, it["horse_id"], bno, it["horse_name"],
                        t_date, t_dist, "", ln_s[:260], "排位PDF"
                    ])

            if trial_snippets:
                rec["trial_summary"] = " | ".join(trial_snippets[:3])[:350]
            stats_by_brand[bno] = rec

        print(f"第 {race_no} 場排位 PDF 結構化解析完成：{len(stats_by_brand)} 駒，試閘 {len(pdf_trials)} 筆。")
    except Exception as e:
        print(f"第 {race_no} 場排位 PDF 解析異常: {e}")

    return race_meta, stats_by_brand, pdf_trials


def parse_racecard_page(page, url: str, default_course: str, race_no: int):
    safe_goto(page, url, wait_table_ms=10000)
    soup = BeautifulSoup(page.content(), "html.parser")

    # 僅在「第 X 場」標題附近 350 字內抽取班次／途程／跑道，避免誤抓網頁橫幅「二級賽」
    full_text = soup.get_text(" ", strip=True)
    m_zone = re.search(rf"第\s*{race_no}\s*場(.{{0,350}})", full_text)
    header_snippet = m_zone.group(1) if m_zone else full_text[:500]

    dist_m = re.search(r"(\d{3,4})\s*米", header_snippet)
    distance = int(dist_m.group(1)) if dist_m else ""

    class_m = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_snippet)
    race_class = class_m.group(1) if class_m else ""

    track_m = re.search(r'(草地\s*[-－–]?\s*["「『“][^"」』”]+["」』”]\s*賽道|全天候跑道)', header_snippet)
    course_label = f"{default_course} ({track_m.group(1)})" if track_m else default_course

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

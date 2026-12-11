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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

SCHEMAS = {
    "馬匹檔案": [
        "horse_id", "烙號", "馬名", "進口類別(PP/PPG)", "出生地/馬齡",
        "父系", "外祖父", "練馬師", "現時評分", "季初評分", "馬匹URL", "更新時間"
    ],
    "近6場往績": [
        "run_uid", "horse_id", "烙號", "馬名", "馬季", "場次", "日期", "名次",
        "馬場跑道", "途程", "掛牌", "班次", "檔位", "評分", "騎師", "頭馬距離",
        "獨贏賠率", "實際負磅", "沿途走位", "完成時間", "完賽秒數", "排位體重", "配備",
        "末400秒數", "末200秒數", "餘勢加速差", "同場末400排名", "競賽事件/備註"
    ],
    "當日排位與晨操": [
        "賽日", "場次", "馬場欄位", "途程", "班次", "馬號", "烙號", "馬名",
        "原排檔", "實質檔位", "負磅", "騎師", "練馬師", "配備",
        "晨操14日快操", "騎師親試", "特別因素與獸醫摘要", "馬匹URL", "排位PDF試閘與近績"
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
    for title, headers in SCHEMAS.items():
        if title not in existing_titles:
            ws = ss.add_worksheet(title=title, rows=1000, cols=len(headers))
            ws.update(values=[headers], range_name="A1")
        else:
            ws = existing_titles[title]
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


def fetch_starter_pdf_by_runners(session: requests.Session, race_date: str, race_no: int, runners: list) -> dict:
    """
    以「中文馬名 + 兼容省零烙號 (如 M095 / M95)」精準切出每匹馬在排位 PDF 的完整段落，
    並將試閘紀錄與近績摘要置頂提取，避免截斷或跨馬串位。
    """
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    pdf_url = f"https://racing.hkjc.com/racing/content/PDF/RaceCard/{yyyymmdd}_starter_r{race_no}_chi.pdf"
    result = {}
    try:
        resp = session.get(pdf_url, timeout=15)
        if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
            print(f"第 {race_no} 場排位 PDF 尚未發布或不可用 ({resp.status_code})")
            return result

        reader = PdfReader(BytesIO(resp.content))
        raw_text = "\n".join(p.extract_text() or "" for p in reader.pages)
        clean_text = re.sub(r"[ \t]+", " ", raw_text)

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
        for idx, (start_pos, bno) in enumerate(anchors):
            end_pos = anchors[idx + 1][0] if idx + 1 < len(anchors) else len(clean_text)
            block = clean_text[start_pos:end_pos].strip()

            # 優先抽出包含「試閘」的關鍵段落置頂
            trial_lines = [
                ln.strip() for ln in block.splitlines()
                if "試閘" in ln or "閘" in ln
            ]
            compact_block = re.sub(r"\s+", " ", block)
            if trial_lines:
                trial_summary = " / ".join(trial_lines)[:350]
                result[bno] = f"[試閘摘要] {trial_summary} ｜ [完整摘要] {compact_block[:750]}"
            else:
                result[bno] = compact_block[:950]

        print(f"第 {race_no} 場排位 PDF 解析成功，取得 {len(result)} 駒完整資料。")
    except Exception as e:
        print(f"第 {race_no} 場排位 PDF 解析異常: {e}")
    return result


def parse_racecard_page(page, url: str, default_course: str):
    safe_goto(page, url, wait_table_ms=10000)
    soup = BeautifulSoup(page.content(), "html.parser")
    full_text = soup.get_text(" ", strip=True)

    dist_m = re.search(r"(\d{3,4})\s*米", full_text)
    distance = int(dist_m.group(1)) if dist_m else ""

    class_m = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲)", full_text)
    race_class = class_m.group(1) if class_m else ""

    track_m = re.search(r'(草地\s*-\s*"[^"]+"\s*賽道|全天候跑道)', full_text)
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
                continue

            horse_id = m_id.group(1).upper()
            brand_no = horse_id.split("_")[-1]
            horse_name = a_horse.get_text(strip=True) or brand_no
            horse_url = f"https://racing.hkjc.com/zh-hk/local/information/horse?horseid={horse_id}"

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
                "horse_url": horse_url,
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


def scrape_simple_table_rows(page, url: str):
    safe_goto(page, url, wait_table_ms=3000)
    soup = BeautifulSoup(page.content(), "html.parser")
    rows = []
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if tds:
            rows.append(tds)
    return rows


def fetch_horse_profile_and_runs(session: requests.Session, horse_id: str, known_name: str = "", limit: int = 6):
    horse_url = f"https://racing.hkjc.com/zh-hk/local/information/horse?horseid={horse_id}"
    brand_no = horse_id.split("_")[-1]
    resp = session.get(horse_url, timeout=15)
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
    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M")

    profile = [
        horse_id, brand_no, name_zh, import_type, meta.get("出生地/馬齡", ""),
        meta.get("父系", ""), meta.get("外祖父", ""), meta.get("練馬師", ""),
        parse_int(meta.get("現時評分")), parse_int(meta.get("季初評分")),
        horse_url, now_str
    ]

    runs = []
    current_season = ""
    for tbl in soup.find_all("table"):
        txt = tbl.get_text()
        if "場次" in txt and "沿途走位" in txt and "完成時間" in txt:
            for tr in tbl.find_all("tr"):
                tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if not tds:
                    continue
                if "馬季" in tds[0]:
                    current_season = tds[0].replace("馬季", "").strip()
                    continue
                if len(tds) >= 18 and tds[0].isdigit() and len(runs) < limit:
                    race_no = int(tds[0])
                    s_clean = current_season.replace("/", "") or "NA"
                    run_uid = f"{s_clean}_{race_no}_{brand_no}"
                    try:
                        dt_str = datetime.strptime(tds[2], "%d/%m/%y").strftime("%Y-%m-%d")
                    except ValueError:
                        dt_str = tds[2]
                    runs.append([
                        run_uid, horse_id, brand_no, name_zh, current_season,
                        race_no, dt_str, tds[1], tds[3], parse_int(tds[4]),
                        tds[5], tds[6], parse_int(tds[7]), parse_int(tds[8]),
                        tds[10], tds[11], tds[12], parse_int(tds[13]),
                        tds[14], tds[15], time_str_to_seconds(tds[15]),
                        parse_int(tds[16]), tds[17], "", "", "", "", ""
                    ])
            break
    return profile, runs


def fetch_sectionals_by_date(page, race_date_ymd: str) -> dict:
    """
    使用 Playwright 開啟 displaysectionaltime?racedate=DD/MM/YYYY&All=True，
    單頁一次讀取整日所有場次分段時間，回傳 {horse_id: (末400, 末200, 餘勢加速差, 同場末400排名)}
    """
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
                secs = [float(x) for x in re.findall(r"\b\d{2}\.\d{2}\b", tr.get_text(" ", strip=True))]
                if len(secs) >= 3 and abs((secs[-2] + secs[-1]) - secs[-3]) <= 0.05:
                    items.append({
                        "hid": hid,
                        "last_400": secs[-3],
                        "last_200": secs[-1],
                        "delta": round(secs[-1] - secs[-2], 2)
                    })
            if items:
                items.sort(key=lambda x: x["last_400"])
                for idx, it in enumerate(items):
                    result[it["hid"]] = (it["last_400"], it["last_200"], it["delta"], idx + 1)
    except Exception as e:
        print(f"讀取 {race_date_ymd} 分段時間失敗: {e}")
    return result


def upsert_sheet_rows(ws, key_col_idx: int, new_rows: list):
    if not new_rows:
        return
    all_values = ws.get_all_values()
    header = SCHEMAS.get(ws.title, all_values[0])
    data_rows = all_values[1:]

    index_map = {}
    for idx, row in enumerate(data_rows):
        if len(row) > key_col_idx and row[key_col_idx]:
            index_map[row[key_col_idx]] = idx

    for r in new_rows:
        key = str(r[key_col_idx])
        if key in index_map:
            data_rows[index_map[key]] = r
        else:
            index_map[key] = len(data_rows)
            data_rows.append(r)

    ws.clear()
    ws.update(values=[header] + data_rows, range_name="A1")


def run_prerace(ss, page, session: requests.Session, race_date: str, racecourse: str, max_race: int):
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("近6場往績")

    today_hkt = datetime.now(HKT).strftime("%Y-%m-%d")
    horse_updated_today = set()
    for r in ws_horse.get_all_values()[1:]:
        if r and r[-1].startswith(today_hkt) and len(r) >= 3 and r[2] != r[1]:
            horse_updated_today.add(r[0])

    existing_runs_vals = ws_runs.get_all_values()
    existing_sec_by_uid = {}
    for r in existing_runs_vals[1:]:
        if len(r) >= 27 and r[0] and r[23]:
            existing_sec_by_uid[r[0]] = (r[23], r[24], r[25], r[26])

    all_entries = []
    discovered_horses = {}

    for r_no in range(1, max_race + 1):
        base_q = f"racedate={race_date}&Racecourse={racecourse}&RaceNo={r_no}"
        card_info = parse_racecard_page(
            page,
            f"https://racing.hkjc.com/zh-hk/local/information/racecard?{base_q}",
            racecourse
        )
        runners = card_info["runners"]
        pdf_map = fetch_starter_pdf_by_runners(session, race_date, r_no, runners)

        tw_rows = scrape_simple_table_rows(
            page, f"https://racing.hkjc.com/zh-hk/local/information/localtrackwork?{base_q}"
        )
        ef_rows = scrape_simple_table_rows(
            page, f"https://racing.hkjc.com/zh-hk/local/information/exceptionalfactors?{base_q}"
        )
        vet_rows = scrape_simple_table_rows(
            page, f"https://racing.hkjc.com/zh-hk/local/information/veterinaryrecord?{base_q}"
        )

        tw_text_by_no = {}
        for r in tw_rows:
            if r and r[0].isdigit():
                tw_text_by_no[r[0]] = " ".join(r[1:])

        ef_text_by_brand = {}
        for r in ef_rows:
            joined = " ".join(r)
            m_b = re.search(r"\b([A-Z]\d{3})\b", joined)
            if m_b:
                ef_text_by_brand[m_b.group(1)] = joined[:120]

        vet_text_by_brand = {}
        for r in vet_rows:
            joined = " ".join(r)
            m_b = re.search(r"\b([A-Z]\d{3})\b", joined)
            if m_b:
                vet_text_by_brand[m_b.group(1)] = joined[:120]

        scratched_draws = [it["raw_draw"] for it in runners if it["is_scr"] and it["raw_draw"]]

        for item in runners:
            if item["is_scr"]:
                continue

            hid = item["horse_id"]
            bno = item["brand_no"]
            hname = item["horse_name"]
            hno = item["horse_no"]
            discovered_horses[hid] = hname

            rd = item["raw_draw"]
            actual_draw = rd - sum(1 for sd in scratched_draws if sd < rd) if rd else ""

            tw_raw = tw_text_by_no.get(hno, "")
            fast_cnt = len(re.findall(r"\b\d{2}\.\d\b", tw_raw))
            jockey_name = item["jockey"]
            jockey_base = jockey_name.split("(")[0].strip()
            jockey_trial = "是" if (jockey_base and jockey_base in tw_raw) else "否/助手"

            notes = []
            if bno in ef_text_by_brand:
                notes.append(f"[特別] {ef_text_by_brand[bno]}")
            if bno in vet_text_by_brand:
                notes.append(f"[獸醫] {vet_text_by_brand[bno]}")

            all_entries.append([
                race_date, r_no, card_info["course_label"],
                card_info["distance"], card_info["race_class"],
                hno, bno, hname, rd, actual_draw,
                item["weight"], jockey_name, item["trainer"], item["gear"],
                fast_cnt, jockey_trial, " | ".join(notes),
                item["horse_url"], pdf_map.get(bno, "")
            ])

    ws_card.clear()
    ws_card.update(values=[SCHEMAS["當日排位與晨操"]] + all_entries, range_name="A1")
    print(f"[{round(time.time() - t0, 1)}s] 排位與完整 PDF 寫入完成 ({len(all_entries)} 筆)。")

    target_horses = [
        (hid, hname) for hid, hname in sorted(discovered_horses.items())
        if hid not in horse_updated_today
    ]

    new_profiles = []
    raw_runs = []

    if target_horses:
        with ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(fetch_horse_profile_and_runs, session, hid, hname, 6): (hid, hname)
                for hid, hname in target_horses
            }
            for fut in as_completed(future_map):
                hid, hname = future_map[fut]
                try:
                    prof, runs = fut.result()
                    new_profiles.append(prof)
                    for run in runs:
                        uid = run[0]
                        if uid in existing_sec_by_uid:
                            run[23], run[24], run[25], run[26] = existing_sec_by_uid[uid]
                        raw_runs.append(run)
                except Exception as e:
                    print(f"抓取 {hid} ({hname}) 失敗: {e}")

        upsert_sheet_rows(ws_horse, 0, new_profiles)
        upsert_sheet_rows(ws_runs, 0, raw_runs)

    # 檢查近6場往績中所有仍缺末400秒數的賽日，透過 All=True 單頁整日批量補齊
    latest_runs_vals = ws_runs.get_all_values()
    if len(latest_runs_vals) >= 2:
        missing_dates = sorted({
            r[6] for r in latest_runs_vals[1:]
            if len(r) >= 27 and r[6] and not r[23]
        })
        if missing_dates:
            print(f"[{round(time.time() - t0, 1)}s] 開始批量補齊 {len(missing_dates)} 個賽日的末段時間...")
            sec_by_date = {}
            for d_ymd in missing_dates:
                sec_by_date[d_ymd] = fetch_sectionals_by_date(page, d_ymd)

            updated_all_runs = []
            for r in latest_runs_vals[1:]:
                while len(r) < 28:
                    r.append("")
                if not r[23] and r[6] in sec_by_date:
                    sec_info = sec_by_date[r[6]].get(r[1])
                    if sec_info:
                        r[23], r[24], r[25], r[26] = sec_info
                updated_all_runs.append(r)

            ws_runs.clear()
            ws_runs.update(values=[SCHEMAS["近6場往績"]] + updated_all_runs, range_name="A1")

    print(f"[{round(time.time() - t0, 1)}s] 賽前同步全數完成。")


def run_postrace(ss, page, race_date: str):
    ws_runs = ss.worksheet("近6場往績")
    existing_runs = ws_runs.get_all_values()
    if len(existing_runs) < 2:
        return

    ymd = race_date.replace("/", "-")
    sec_map = fetch_sectionals_by_date(page, ymd)
    updated_rows = []
    for row in existing_runs[1:]:
        while len(row) < 28:
            row.append("")
        if row[6] == ymd and row[1] in sec_map:
            row[23], row[24], row[25], row[26] = sec_map[row[1]]
            updated_rows.append(row)

    upsert_sheet_rows(ws_runs, 0, updated_rows)
    print(f"賽後分段補齊完成：更新 {len(updated_rows)} 筆紀錄。")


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
                run_postrace(ss, page, r_date)
            else:
                run_prerace(ss, page, session, r_date, r_course, max_race)
        browser.close()


if __name__ == "__main__":
    main()

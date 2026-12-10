import os
import re
import time
from datetime import datetime

import google.auth
import gspread
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

SCHEMAS = {
    "馬匹檔案": [
        "horse_id", "烙號", "馬名", "進口類別(PP/PPG)", "出生地/馬齡",
        "父系", "外祖父", "練馬師", "現時評分", "季初評分", "更新時間"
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
        "晨操14日快操", "騎師親試", "特別因素與獸醫摘要"
    ],
    "賽後覆盤與跑道狀態": [
        "賽日", "場次", "馬場欄位", "掛牌", "實測黃金跑線", "實測步速傾向", "劇本3覆蓋", "注碼陣式檢討"
    ]
}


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
            if not ws.row_values(1):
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


def safe_goto(page, url: str):
    """使用 domcontentloaded 與明確表格等待，避免被背景輪詢或防火牆卡住"""
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("table", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1500)


def detect_active_meeting(page):
    safe_goto(page, "https://racing.hkjc.com/zh-hk/local/information/racecard")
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


def scrape_dynamic_page_tables(page, url: str):
    safe_goto(page, url)
    soup = BeautifulSoup(page.content(), "html.parser")

    horse_links = {}
    for a in soup.find_all("a", href=re.compile(r"horseid=")):
        m = re.search(r"horseid=([A-Z0-9_]+)", a["href"], re.I)
        if m:
            hid = m.group(1).upper()
            bno = hid.split("_")[-1]
            horse_links[bno] = hid
            name = a.get_text(strip=True)
            if name:
                horse_links[name] = hid

    rows = []
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if tds:
            rows.append(tds)
    return soup, rows, horse_links


def fetch_horse_profile_and_runs(horse_id: str, limit: int = 6):
    url = f"https://racing.hkjc.com/zh-hk/local/information/horse?horseid={horse_id}"
    brand_no = horse_id.split("_")[-1]
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")

    title_text = soup.title.get_text(strip=True) if soup.title else ""
    name_zh = title_text.split("(")[0].strip() if "(" in title_text else brand_no

    meta = {}
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) >= 3 and tds[1] == ":":
            meta[tds[0].replace(" ", "")] = tds[2]

    raw_import = meta.get("進口類別", "")
    import_type = "PPG" if "自購新馬" in raw_import else ("PP" if "自購馬" in raw_import else raw_import)
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M")

    profile = [
        horse_id, brand_no, name_zh, import_type, meta.get("出生地/馬齡", ""),
        meta.get("父系", ""), meta.get("外祖父", ""), meta.get("練馬師", ""),
        parse_int(meta.get("現時評分")), parse_int(meta.get("季初評分")), now_str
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


def fetch_sectionals_map(race_date_ymd: str, race_no: int):
    yyyy, mm, dd = race_date_ymd.split("-")
    url = f"https://racing.hkjc.com/zh-hk/local/information/displaysectionaltime?racedate={dd}/{mm}/{yyyy}&RaceNo={race_no}"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    for tr in soup.find_all("tr"):
        a = tr.find("a", href=re.compile(r"horseid="))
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
    items.sort(key=lambda x: x["last_400"])
    return {
        it["hid"]: (it["last_400"], it["last_200"], it["delta"], idx + 1)
        for idx, it in enumerate(items)
    }


def upsert_sheet_rows(ws, key_col_idx: int, new_rows: list):
    if not new_rows:
        return
    all_values = ws.get_all_values()
    header = all_values[0]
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


def run_prerace(ss, page, race_date: str, racecourse: str, max_race: int):
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("近6場往績")

    existing_horses = {
        r[0]: r[10] for r in ws_horse.get_all_values()[1:] if len(r) >= 11
    }
    all_entries = []
    discovered_horse_ids = set()

    for r_no in range(1, max_race + 1):
        base_q = f"racedate={race_date}&Racecourse={racecourse}&RaceNo={r_no}"
        _, card_rows, links = scrape_dynamic_page_tables(
            page, f"https://racing.hkjc.com/zh-hk/local/information/racecard?{base_q}"
        )
        _, tw_rows, _ = scrape_dynamic_page_tables(
            page, f"https://racing.hkjc.com/zh-hk/local/information/localtrackwork?{base_q}"
        )
        _, ef_rows, _ = scrape_dynamic_page_tables(
            page, f"https://racing.hkjc.com/zh-hk/local/information/exceptionalfactors?{base_q}"
        )
        _, vet_rows, _ = scrape_dynamic_page_tables(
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

        race_runners = []
        scratched_draws = []
        for r in card_rows:
            if len(r) >= 10 and r[0].isdigit():
                joined = " ".join(r)
                m_b = re.search(r"\b([A-Z]\d{3})\b", joined)
                if not m_b:
                    continue
                brand_no = m_b.group(1)
                horse_no = r[0]
                is_scr = "退出" in joined
                draw_candidates = [int(x) for x in r[2:9] if x.isdigit() and 1 <= int(x) <= 14]
                raw_draw = draw_candidates[0] if draw_candidates else 0
                if is_scr and raw_draw:
                    scratched_draws.append(raw_draw)

                hid = links.get(brand_no)
                if hid and not is_scr:
                    discovered_horse_ids.add(hid)

                race_runners.append({
                    "horse_no": horse_no,
                    "brand_no": brand_no,
                    "raw_row": r,
                    "raw_draw": raw_draw,
                    "is_scr": is_scr
                })

        for item in race_runners:
            if item["is_scr"]:
                continue
            rd = item["raw_draw"]
            actual_draw = rd - sum(1 for sd in scratched_draws if sd < rd) if rd else ""
            bno = item["brand_no"]
            hno = item["horse_no"]
            r_cells = item["raw_row"]

            tw_raw = tw_text_by_no.get(hno, "")
            fast_cnt = len(re.findall(r"\b\d{2}\.\d\b", tw_raw))
            jockey_name = r_cells[6] if len(r_cells) > 6 else ""
            jockey_trial = "是" if (jockey_name and jockey_name in tw_raw) else "否/助手"

            notes = []
            if bno in ef_text_by_brand:
                notes.append(f"[特別] {ef_text_by_brand[bno]}")
            if bno in vet_text_by_brand:
                notes.append(f"[獸醫] {vet_text_by_brand[bno]}")

            all_entries.append([
                race_date, r_no, racecourse, "", "", hno, bno,
                r_cells[2] if len(r_cells) > 2 else "",
                rd, actual_draw,
                r_cells[4] if len(r_cells) > 4 else "",
                jockey_name,
                r_cells[7] if len(r_cells) > 7 else "",
                r_cells[-1] if r_cells else "",
                fast_cnt, jockey_trial, " | ".join(notes)
            ])

    ws_card.clear()
    ws_card.update(values=[SCHEMAS["當日排位與晨操"]] + all_entries, range_name="A1")

    new_profiles = []
    new_runs = []
    sectional_cache = {}

    for hid in sorted(discovered_horse_ids):
        if hid in existing_horses:
            continue
        try:
            prof, runs = fetch_horse_profile_and_runs(hid, limit=6)
            new_profiles.append(prof)
            for run in runs:
                key = (run[6], run[5])
                if key not in sectional_cache:
                    sectional_cache[key] = fetch_sectionals_map(run[6], run[5])
                    time.sleep(0.8)
                sec_info = sectional_cache[key].get(hid)
                if sec_info:
                    run[23], run[24], run[25], run[26] = sec_info
                new_runs.append(run)
            time.sleep(1.0)
        except Exception as e:
            print(f"抓取 {hid} 失敗: {e}")

    upsert_sheet_rows(ws_horse, 0, new_profiles)
    upsert_sheet_rows(ws_runs, 0, new_runs)
    print(f"賽前同步完成：排位 {len(all_entries)} 筆，新增馬匹檔案 {len(new_profiles)} 匹。")


def run_postrace(ss, page, race_date: str, racecourse: str, max_race: int):
    ws_runs = ss.worksheet("近6場往績")
    existing_runs = ws_runs.get_all_values()
    if len(existing_runs) < 2:
        return

    ymd = race_date.replace("/", "-")
    updated_rows = []
    for r_no in range(1, max_race + 1):
        sec_map = fetch_sectionals_map(ymd, r_no)
        for row in existing_runs[1:]:
            if len(row) >= 28 and row[6] == ymd and str(row[5]) == str(r_no):
                hid = row[1]
                if hid in sec_map:
                    row[23], row[24], row[25], row[26] = sec_map[hid]
                    updated_rows.append(row)
        time.sleep(0.8)

    upsert_sheet_rows(ws_runs, 0, updated_rows)
    print(f"賽後分段補齊完成：更新 {len(updated_rows)} 筆紀錄。")


def main():
    ss = connect_sheets()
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
                run_postrace(ss, page, r_date, r_course, max_race)
            else:
                run_prerace(ss, page, r_date, r_course, max_race)
        browser.close()


if __name__ == "__main__":
    main()

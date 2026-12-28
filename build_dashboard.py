import argparse
from datetime import datetime, timezone, timedelta
import json
import math
import os
import re
import time

import google.auth
import gspread
from gspread.utils import rowcol_to_a1

from hkjc_quant import (
    analyze_race_quant,
    compute_empirical_standards,
    compute_weight_metrics,
    filter_active_runners_and_recalc_draws,
    filter_records_before_date,
    infer_tactical_overrides_from_ai_row,
    is_awt_track,
    is_hv_track,
    norm_date,
    parse_inday_bias_state,
    parse_odds_cell_map,
)

HKT = timezone(timedelta(hours=8))

AI_SHEET_TITLE = "AI場次分析建議"
AI_HEADERS = [
    "ai_uid", "賽日", "場次", "更新時間(HKT)", "出擊判定", "判定標籤",
    "場地幾何標籤", "步速預判標籤", "觸發劇本", "建議投注陣式", "建議投注組合",
    "彩池數學與實賠檢核", "動態PQ開關", "核心推演理據", "魔鬼代言人自檢", "焦點馬定位明細",
    "AI勝率排名明細", "最後400米走位推演"
]


def safe_int(val, default=""):
    s = str(val or "").strip()
    return int(s) if s.isdigit() else default


def safe_float(val, default=None):
    s = str(val or "").strip().replace("%", "")
    try:
        return float(s) if s else default
    except ValueError:
        return default


def connect_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds, _ = google.auth.default(scopes=scopes)
    gc = gspread.authorize(creds)
    ss = gc.open_by_key(os.environ["GOOGLE_SHEET_ID"].strip())

    # 確保「AI場次分析建議」工作表與 18 欄標題已建立
    titles = {ws.title: ws for ws in ss.worksheets()}
    if AI_SHEET_TITLE not in titles:
        ws = ss.add_worksheet(title=AI_SHEET_TITLE, rows=500, cols=len(AI_HEADERS))
        ws.update(values=[AI_HEADERS], range_name=f"A1:{rowcol_to_a1(1, len(AI_HEADERS))}")
    else:
        ws = titles[AI_SHEET_TITLE]
        existing_headers = ws.row_values(1)
        if existing_headers != AI_HEADERS:
            if ws.col_count < len(AI_HEADERS):
                ws.resize(cols=len(AI_HEADERS))
            ws.update(values=[AI_HEADERS], range_name=f"A1:{rowcol_to_a1(1, len(AI_HEADERS))}")
    return ss


def _values_to_records(vals: list) -> list:
    if len(vals) < 2:
        return []
    headers = vals[0]
    records = []
    for row in vals[1:]:
        if not any(str(c).strip() for c in row):
            continue
        rec = {
            headers[i].strip(): (str(row[i]).strip() if i < len(row) else "")
            for i in range(len(headers))
            if str(headers[i]).strip()
        }
        records.append(rec)
    return records


def batch_read_sheets(ss, sheet_titles: list[str]) -> dict[str, list[dict]]:
    """以單次 values_batch_get 批次讀取全部工作表（大幅降低 90% 讀取配額），遇 429 自動重試，絕不靜默回傳空表覆寫前端。"""
    available = {ws.title for ws in ss.worksheets()}
    to_fetch = [t for t in sheet_titles if t in available]
    result = {t: [] for t in sheet_titles}
    if not to_fetch:
        return result

    last_err = None
    for attempt in range(4):
        try:
            resp = ss.values_batch_get(ranges=to_fetch)
            value_ranges = resp.get("valueRanges", [])
            for title, vr in zip(to_fetch, value_ranges):
                result[title] = _values_to_records(vr.get("values", []))
            return result
        except Exception as e:
            last_err = e
            if "429" in str(e) or "Quota" in str(e) or "RATE_LIMIT" in str(e):
                wait_s = 15 * (attempt + 1)
                print(f"Google Sheets API 讀取配額暫滿 (429)，等待 {wait_s} 秒後重試 ({attempt + 1}/4)...")
                time.sleep(wait_s)
                continue
            raise
    raise RuntimeError(f"批次讀取 Google Sheets 失敗，中止產出以免空白資料覆寫 dashboard_data.json：{last_err}")


def sheet_to_records(ss, title: str) -> list:
    try:
        ws = ss.worksheet(title)
        return _values_to_records(ws.get_all_values())
    except Exception as e:
        if "429" in str(e) or "Quota" in str(e):
            raise
        print(f"讀取工作表 {title} 略過: {e}")
        return []


def parse_focus_horses(raw_str: str) -> dict:
    """解析格式：'6:包廂核心膽:艾兆禮親試2檔 || 14:雙重硬傷熱:升班抽12檔'"""
    result = {}
    if not raw_str:
        return result
    chunks = [c.strip() for c in raw_str.replace("\n", "||").split("||") if c.strip()]
    for ch in chunks:
        parts = [p.strip() for p in ch.split(":", 2)]
        if len(parts) >= 2:
            hno = "".join(c for c in parts[0] if c.isdigit())
            if hno:
                tag = parts[1][:12] if parts[1] else "焦點馬"
                note = parts[2] if len(parts) >= 3 else ""
                result[hno] = (tag, note)
    return result


def parse_win_prob_ranks(raw_str: str) -> dict:
    """解析 Gemini 寫入之 Q 欄：'2:1:28% || 9:2:19% || 10:3:14%'"""
    result = {}
    if not raw_str:
        return result
    chunks = [c.strip() for c in raw_str.replace("\n", "||").split("||") if c.strip()]
    for ch in chunks:
        parts = [p.strip() for p in ch.split(":")]
        if len(parts) >= 3:
            hno = "".join(c for c in parts[0] if c.isdigit())
            rank = safe_int(parts[1], None)
            prob = safe_float(parts[2], None)
            if hno and rank is not None and prob is not None:
                result[hno] = {"ai_win_rank": rank, "ai_win_prob": round(prob, 1)}
    return result


def parse_gemini_sim_400m(raw_str: str) -> dict:
    """
    解析 Gemini 寫入之 R 欄：
    '馬號:400m馬位:400m疊:終點疊:末400秒:衝線名次:馬位差:跑線簡評'
    """
    result = {}
    if not raw_str:
        return result
    chunks = [c.strip() for c in raw_str.replace("\n", "||").split("||") if c.strip()]
    for ch in chunks:
        parts = [p.strip() for p in ch.split(":", 7)]
        if len(parts) >= 7:
            hno = "".join(c for c in parts[0] if c.isdigit())
            pos_l = safe_float(parts[1], 3.0)
            lane_400 = safe_float(parts[2], 2.0)
            lane_fin = safe_float(parts[3], 2.5)
            t400 = safe_float(parts[4], 22.8)
            sim_rank = safe_int(parts[5], 99)
            margin_l = safe_float(parts[6], 0.0)
            tactic = parts[7] if len(parts) >= 8 else "AI 推演跑線"
            if hno and isinstance(sim_rank, int):
                t400 = max(20.5, min(26.5, t400))
                t1 = t400 * 0.495
                t2 = t400 * 0.505
                v1_mps = 200.0 / t1
                v2_mps = 200.0 / t2
                x0 = 400.0 + pos_l * 2.4
                t_200m = (x0 - 200.0) / v1_mps
                t_finish = t_200m + 200.0 / v2_mps
                lane_200 = round((lane_400 + lane_fin) * 0.5, 2)
                result[hno] = {
                    "hno": hno,
                    "source": "gemini_ai",
                    "pos_400m_lengths": round(pos_l, 2),
                    "x0": round(x0, 2),
                    "lane_400": round(lane_400, 2),
                    "lane_200": lane_200,
                    "lane_finish": round(lane_fin, 2),
                    "v1_kmh": round(v1_mps * 3.6, 1),
                    "v2_kmh": round(v2_mps * 3.6, 1),
                    "t_200m": round(t_200m, 2),
                    "t_finish": round(t_finish, 2),
                    "sim_rank": sim_rank,
                    "margin_lengths": round(margin_l, 2),
                    "tactic_note": tactic
                }
    if result:
        ordered = sorted(result.values(), key=lambda s: (s["sim_rank"], s["margin_lengths"]))
        base_win_t = min(s["t_finish"] for s in ordered)
        base_v2_mps = ordered[0]["v2_kmh"] / 3.6 if ordered[0]["v2_kmh"] > 0 else 17.5
        for idx, s in enumerate(ordered):
            if idx == 0:
                s["t_finish"] = round(base_win_t, 2)
            else:
                target_t = base_win_t + (s["margin_lengths"] * 2.4) / base_v2_mps
                s["t_finish"] = round(max(ordered[idx - 1]["t_finish"] + 0.03, target_t), 2)
                if s["t_200m"] >= s["t_finish"] - 5.0:
                    s["t_200m"] = round(s["t_finish"] * 0.5, 2)
    return result


def parse_devils_advocate(raw_str: str):
    """解析格式：'① 熱門穩陣點：... || ② 最大翻車劇本：...'"""
    if not raw_str:
        return "待 Gemini 排程任務寫入反方自檢。", "待 Gemini 排程任務寫入翻車劇本。"
    parts = [p.strip() for p in raw_str.replace("\n", "||").split("||") if p.strip()]
    p1 = parts[0] if len(parts) >= 1 else raw_str
    p2 = parts[1] if len(parts) >= 2 else "請留意臨場步速與跑道偏差變化。"
    return p1, p2


def format_runner_form(h_runs: list, h_trials: list, imp_type: str, cd_rec: str) -> str:
    if h_runs:
        lr = h_runs[0]
        l400 = f"末400:{lr['末400秒數']}s" if lr.get("末400秒數") else "末段未明"
        inc = str(lr.get("競賽事件/備註", "")).strip()
        inc_short = (inc[:42] + "…") if len(inc) > 42 else inc
        base = (
            f"上仗{lr.get('名次', '')}名 ({lr.get('途程', '')}m/{lr.get('掛牌', '')}/"
            f"走位:{lr.get('沿途走位', '')}/{l400}/*{lr.get('場次', '')}場)"
        )
        if inc_short and inc_short not in ("無特別報告。", "無特別事件"):
            base += f" · {inc_short}"
    elif h_trials:
        lt = h_trials[0]
        base = (
            f"初出新馬({imp_type}) · 試閘{len(h_trials)}課：最新 {lt.get('試閘日期', '')} "
            f"{str(lt.get('試閘詳情(組別/騎師/途程/時間)', ''))[:45]}"
        )
    else:
        base = f"訪港/初出({imp_type}) · 無香港往績"

    if cd_rec and cd_rec != "0(0-0-0-0-0)":
        base += f" | 同場同程:{cd_rec}"
    return base


def get_std_final_400(std_rows: list, course_code: str, dist: int, r_class: str) -> float:
    is_awt = is_awt_track(course_code)
    is_hv = is_hv_track(course_code)
    for row in std_rows:
        try:
            r_dist = safe_int(row.get("途程"), 0)
            r_cls = row.get("班次", "").strip()
            track = row.get("馬場跑道", "")
            track_match = (
                (is_awt and is_awt_track(track))
                or (is_hv and not is_awt and "跑馬地" in track)
                or (not is_hv and not is_awt and "沙田草地" in track)
            )
            if track_match and r_dist == dist and r_cls == r_class:
                s400 = safe_float(row.get("標準末400秒數"))
                if s400 and 20.0 <= s400 <= 27.0:
                    return s400
        except Exception:
            continue

    base_map = {1000: 22.55, 1200: 22.75, 1400: 22.90, 1600: 23.15, 1650: 23.25, 1800: 23.40, 2000: 23.60, 2200: 23.75, 2400: 23.90}
    base = base_map.get(dist, 23.00)
    if is_awt:
        base += 0.35
    if any(k in r_class for k in ("一級賽", "二級賽", "三級賽", "G1", "G2", "G3", "第一班")):
        base -= 0.30
    elif "第五班" in r_class:
        base += 0.25
    return round(base, 2)


def parse_wind_speed(wind_str: str) -> float:
    s = str(wind_str or "")
    # 自動過濾舊表殘留的 WindTracker 靜態風力圖例假數值 (41km/h / 62km/h)
    if "41km/h" in s.replace(" ", "") and "62km/h" in s.replace(" ", ""):
        return 0.0
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*km/h", s, flags=re.I)]
    return nums[0] if nums else 0.0


def fallback_simulate_and_rank(
    r_cards: list,
    runs_by_hid: dict,
    trials_by_hid: dict,
    focus_map: dict,
    win_map: dict,
    dist: int,
    course_code: str,
    pace_tag: str,
    std_400: float,
    wind_kmh: float,
    going: str
):
    """當雲端 AI 尚未寫入 Q/R 欄時的備援計算（已修正全天候泥地識別與外檔條件式走位）"""
    is_fast_pace = any(k in str(pace_tag) for k in ("偏快", "互燒", "快步速", "消耗"))
    is_awt = is_awt_track(course_code)
    is_hv = is_hv_track(course_code)
    is_st_1000 = (not is_awt) and (not is_hv) and (dist == 1000)

    raw_runners = []
    for rc in r_cards:
        hno = str(rc.get("馬號", "")).strip()
        hid = rc.get("horse_id", "")
        h_runs = runs_by_hid.get(hid, [])
        draw = safe_int(rc.get("實質檔位"), 7)
        if not isinstance(draw, int):
            draw = 7
        gear = str(rc.get("配備", "") or "")
        role_tag, _ = focus_map.get(hno, ("一般", ""))
        win_odds = safe_float(win_map.get(hno), 20.0)
        is_unraced = len(h_runs) == 0

        c400 = 5.5 + (draw - 1) * 0.42 if is_unraced else 3.5 + (draw - 1) * 0.40
        for run in h_runs[:1]:
            toks = [int(x) for x in str(run.get("沿途走位", "")).split() if x.isdigit()]
            if toks:
                c400 = toks[-2] if len(toks) >= 2 else toks[0]
        if any(g in gear for g in ("B1", "CP1")):
            c400 -= 1.4

        implied = 1.0 / max(1.2, win_odds)
        mult = 1.0
        if any(k in role_tag for k in ("核心", "包廂", "配備變", "降班", "精銳")):
            mult = 1.25
        elif any(k in role_tag for k in ("雙重硬傷", "外疊警示", "外檔硬傷", "重創")):
            mult = 0.72
        elif is_unraced:
            mult = 0.75
        raw_runners.append({
            "hno": hno, "draw": draw, "c400": c400, "is_unraced": is_unraced,
            "role_tag": role_tag, "score": implied * mult
        })

    total_score = sum(x["score"] for x in raw_runners) or 1.0
    for x in raw_runners:
        x["ai_win_prob"] = round((x["score"] / total_score) * 100.0, 1)

    prob_ranked = sorted(raw_runners, key=lambda x: (-x["ai_win_prob"], int(x["hno"])))
    prob_map = {}
    for idx, x in enumerate(prob_ranked, start=1):
        prob_map[x["hno"]] = {"ai_win_rank": idx, "ai_win_prob": x["ai_win_prob"]}

    pace_sorted = sorted(raw_runners, key=lambda x: (x["c400"], x["draw"]))
    sim_map = {}
    for idx, x in enumerate(pace_sorted):
        pos_l = round(idx * (0.95 if is_fast_pace else 0.80), 2)
        d = x["draw"]
        if is_st_1000:
            lane_400, lane_fin = (6.5, 6.8) if d >= 10 else ((4.5, 5.9) if d >= 6 else (1.6, 3.8))
            tactic = f"{d}檔下方外欄衝刺" if d >= 10 else f"{d}檔靠向外欄"
        elif pos_l <= 1.5:
            lane_400, lane_fin = (1.0, 1.1) if d <= 6 else (1.8, 1.8)
            tactic = "貼上方內欄領放" if d <= 6 else "外檔切入跟領"
        elif pos_l <= 4.5:
            lane_400, lane_fin = (1.2, 2.3) if d <= 4 else ((2.4, 3.2) if d <= 8 else (3.6, 4.6))
            tactic = f"{d}檔包廂移出望空" if d <= 4 else ("中疊跟前衝刺" if d <= 8 else f"{d}檔外疊蝕位")
        else:
            lane_400, lane_fin = (1.5, 4.0) if d <= 4 else ((2.6, 4.8) if d <= 9 else (3.8, 6.2))
            tactic = "直路拉出外疊衝刺"

        rank = prob_map[x["hno"]]["ai_win_rank"]
        margin_l = 0.0 if rank == 1 else round((rank - 1) * 0.72, 2)
        t_fin = round(std_400 + margin_l * 0.14, 2)
        x0 = round(400.0 + pos_l * 2.4, 2)
        t_200 = round(t_fin * ((x0 - 200.0) / x0), 2)
        v1 = round(((x0 - 200.0) / max(1.0, t_200)) * 3.6, 1)
        v2 = round((200.0 / max(1.0, t_fin - t_200)) * 3.6, 1)
        sim_map[x["hno"]] = {
            "hno": x["hno"],
            "source": "fallback_aligned",
            "pos_400m_lengths": pos_l,
            "x0": x0,
            "lane_400": lane_400,
            "lane_200": round((lane_400 + lane_fin) * 0.5, 2),
            "lane_finish": lane_fin,
            "v1_kmh": v1,
            "v2_kmh": v2,
            "t_200m": t_200,
            "t_finish": t_fin,
            "sim_rank": rank,
            "margin_lengths": margin_l,
            "tactic_note": tactic
        }
    return prob_map, sim_map


def build_official_race_result(r_cards: list[dict], today_runs_by_hid: dict[str, list[dict]]) -> list[dict]:
    """組裝該場當日官方賽果（獨立於賽前往績 runs，避免日期防洩漏過濾切斷 postmortem 與前端展示）。"""
    results: list[dict] = []
    for rc in r_cards:
        hid = str(rc.get("horse_id", "")).strip()
        if not hid:
            continue
        today_list = today_runs_by_hid.get(hid) or []
        if not today_list:
            continue
        tr = today_list[0]
        pos = safe_int(re.sub(r"[^\d]", "", str(tr.get("名次", ""))))
        if not pos or pos < 1 or pos > 14:
            continue
        hno = str(rc.get("馬號", "")).strip()
        results.append({
            "pos": pos,
            "no": safe_int(hno, 0),
            "name": rc.get("馬名", ""),
            "draw": safe_int(tr.get("檔位") or rc.get("實質檔位"), ""),
            "win_odds": str(tr.get("獨贏賠率", "") or ""),
            "running_pos": str(tr.get("沿途走位", "") or ""),
            "finish_time": str(tr.get("完成時間", "") or ""),
            "last_400": str(tr.get("末400秒數", "") or ""),
            "incident": str(tr.get("競賽事件/備註", "") or "")[:60],
        })
    results.sort(key=lambda x: (x["pos"], safe_int(x["no"], 99)))
    return results


def resolve_dashboard_target_date(valid_dates: list[str], requested_date: str = "") -> str:
    """決定儀表板建置目標賽日：支援顯式 --date / RACE_DATE，不存在或未指定時退回最新賽日。"""
    if not valid_dates:
        return norm_date(requested_date) or ""
    req_norm = norm_date(requested_date)
    if req_norm:
        if req_norm in valid_dates:
            return req_norm
        print(f"⚠️ 指定 RACE_DATE={req_norm} 不存在於排位表（可用：{valid_dates[-3:]}），改用最新賽日 {valid_dates[-1]}。")
    return valid_dates[-1]


def main():
    parser = argparse.ArgumentParser(description="建置 HKJC 儀表板 dashboard_data.json")
    parser.add_argument("--date", default="", help="指定賽日 YYYY/MM/DD 或 YYYY-MM-DD")
    args, _ = parser.parse_known_args()
    requested_date = (args.date or os.environ.get("RACE_DATE", "")).strip()

    ss = connect_sheets()
    all_sheets = batch_read_sheets(
        ss,
        [
            "當日排位與晨操",
            "馬匹檔案",
            "歷季賽績庫",
            "試閘明細庫",
            "跑道標準與紀錄時間",
            "天氣與跑道監測",
            "賠率走勢與彩池快照",
            AI_SHEET_TITLE,
            "賽後覆盤與跑道狀態",
        ],
    )
    card_rows = all_sheets["當日排位與晨操"]
    if not card_rows:
        print("《當日排位與晨操》尚無資料，跳過產出 dashboard_data.json。")
        return

    valid_dates = sorted({norm_date(r.get("賽日")) for r in card_rows if norm_date(r.get("賽日"))})
    target_date = resolve_dashboard_target_date(valid_dates, requested_date) or card_rows[0].get("賽日", "").strip()
    today_cards = [r for r in card_rows if norm_date(r.get("賽日")) == target_date]

    horse_rows = {r["horse_id"]: r for r in all_sheets["馬匹檔案"] if r.get("horse_id")}
    all_runs = all_sheets["歷季賽績庫"]
    all_trials = all_sheets["試閘明細庫"]
    std_rows = all_sheets["跑道標準與紀錄時間"]
    weather_rows = [r for r in all_sheets["天氣與跑道監測"] if norm_date(r.get("賽日")) == target_date]
    odds_rows = [r for r in all_sheets["賠率走勢與彩池快照"] if norm_date(r.get("賽日")) == target_date]
    ai_rows = [r for r in all_sheets[AI_SHEET_TITLE] if norm_date(r.get("賽日")) == target_date]
    post_rows = [r for r in all_sheets["賽後覆盤與跑道狀態"] if norm_date(r.get("賽日")) == target_date]

    runs_by_hid = {}
    for r in filter_records_before_date(all_runs, target_date, ("日期",)):
        hid = r.get("horse_id", "")
        if hid:
            runs_by_hid.setdefault(hid, []).append(r)

    today_runs_by_hid = {}
    for r in all_runs:
        if norm_date(r.get("日期")) == target_date:
            hid = str(r.get("horse_id", "")).strip()
            if hid:
                today_runs_by_hid.setdefault(hid, []).append(r)

    trials_by_hid = {}
    for t in filter_records_before_date(all_trials, target_date, ("試閘日期", "日期")):
        hid = t.get("horse_id", "")
        if hid:
            trials_by_hid.setdefault(hid, []).append(t)

    std_lookup = compute_empirical_standards(std_rows, all_runs, before_date=target_date)

    latest_odds_by_race = {}
    latest_odds_time = ""
    for o in odds_rows:
        ot = o.get("擷取時間(HKT)", "").strip()
        uid = o.get("odds_uid", "").strip()
        is_open = uid.endswith("_OPEN")
        if ot > latest_odds_time:
            latest_odds_time = ot
        try:
            rno = int(o["場次"])
            prev = latest_odds_by_race.get(rno)
            if not prev:
                latest_odds_by_race[rno] = o
            else:
                prev_open = prev.get("odds_uid", "").strip().endswith("_OPEN")
                if (prev_open and not is_open) or (ot >= prev.get("擷取時間(HKT)", "") and not is_open):
                    latest_odds_by_race[rno] = o
        except (ValueError, KeyError):
            continue

    ai_by_race = {}
    for a in ai_rows:
        try:
            rno = int(a["場次"])
            if rno not in ai_by_race or a.get("更新時間(HKT)", "") > ai_by_race[rno].get("更新時間(HKT)", ""):
                ai_by_race[rno] = a
        except (ValueError, KeyError):
            continue

    w_latest = sorted(weather_rows, key=lambda x: x.get("擷取時間(HKT)", ""), reverse=True)[0] if weather_rows else {}
    latest_weather_time = w_latest.get("擷取時間(HKT)", "").strip()
    latest_profile_time = max((h.get("更新時間", "").strip() for h in horse_rows.values()), default="")

    raw_wind_str = w_latest.get("直路風向風速", "--")
    if "41km/h" in str(raw_wind_str).replace(" ", "") and "62km/h" in str(raw_wind_str).replace(" ", ""):
        wind_str = f"{str(raw_wind_str).split()[0]} (待開賽測風儀更新)"
        wind_kmh = 0.0
        wind_grade_clean = "微風/待開測"
    else:
        wind_str = raw_wind_str
        wind_kmh = parse_wind_speed(wind_str)
        wind_grade_clean = w_latest.get("風力強度分級", "微風")

    turf_g = w_latest.get("草地掛牌", "--").strip()
    awt_g = w_latest.get("泥地掛牌", "--").strip()
    has_turf_race = any(not is_awt_track(c.get("馬場欄位", "")) for c in today_cards)
    has_awt_race = any(is_awt_track(c.get("馬場欄位", "")) for c in today_cards)
    if has_turf_race and has_awt_race:
        t_disp = turf_g if turf_g not in ("", "--") else "好地(預設)"
        a_disp = awt_g if awt_g not in ("", "--") else "好地"
        going_str = f"草:{t_disp}｜泥:{a_disp}"
    elif has_awt_race:
        going_str = awt_g if awt_g not in ("", "--") else "好地"
    else:
        going_str = turf_g if turf_g not in ("", "--") else "好地"

    course_code = today_cards[0].get("馬場欄位", "ST").split()[0]
    venue_cn = "跑馬地" if "HV" in course_code else "沙田"

    race_nos = sorted({int(r["場次"]) for r in today_cards if str(r.get("場次", "")).strip().isdigit()})
    races_output = []
    latest_ai_time = ""

    for rno in race_nos:
        r_cards = sorted(
            [r for r in today_cards if safe_int(r.get("場次")) == rno],
            key=lambda x: safe_int(x.get("馬號"), 99)
        )
        if not r_cards:
            continue
        dist = safe_int(r_cards[0].get("途程"), 0)
        r_class = r_cards[0].get("班次", "")
        course_label = r_cards[0].get("馬場欄位", "")
        o_row = latest_odds_by_race.get(rno, {})
        a_row = ai_by_race.get(rno, {})

        if a_row.get("更新時間(HKT)", "") > latest_ai_time:
            latest_ai_time = a_row.get("更新時間(HKT)", "")

        win_map = dict(x.split(":", 1) for x in str(o_row.get("獨贏賠率(WIN)", "")).split(" | ") if ":" in x)
        win_map_num = parse_odds_cell_map(o_row.get("獨贏賠率(WIN)", ""))
        official_result = build_official_race_result(r_cards, today_runs_by_hid)
        active_cards, scratched_runners = filter_active_runners_and_recalc_draws(r_cards, win_map_num)

        pla_map = dict(x.split(":", 1) for x in str(o_row.get("位置賠率(PLA)", "")).split(" | ") if ":" in x)
        qin_top = [x for x in str(o_row.get("連贏熱門前15(QIN)", "")).split(" | ") if ":" in x][:12]
        qpl_top = [x for x in str(o_row.get("位置Q熱門前15(QPL)", "")).split(" | ") if ":" in x][:12]
        qin_all_map = parse_odds_cell_map(o_row.get("連贏完整矩陣(QIN_ALL)", ""))
        qpl_all_map = parse_odds_cell_map(o_row.get("位置Q完整矩陣(QPL_ALL)", ""))

        raw_status = a_row.get("出擊判定", "PASS").upper()
        if raw_status not in ("ACTION", "MICRO", "PASS"):
            raw_status = "PASS"

        focus_map = parse_focus_horses(a_row.get("焦點馬定位明細", ""))
        da1, da2 = parse_devils_advocate(a_row.get("魔鬼代言人自檢", ""))
        reasons_raw = a_row.get("核心推演理據", "")
        reasons_list = (
            [x.strip() for x in reasons_raw.replace("\n", "||").split("||") if x.strip()]
            if reasons_raw else ["尚未執行 Gemini 排程分析，請等待定時任務或手動於 Gemini 執行一次分析寫入《AI場次分析建議》。"]
        )

        pace_tag = a_row.get("步速預判標籤") or f"{dist}m · 待分析"
        bet_combo = a_row.get("建議投注組合") or "待 Gemini 排程任務寫入組合"
        std_400 = get_std_final_400(std_rows, course_label, dist, r_class)

        gemini_prob_map = parse_win_prob_ranks(a_row.get("AI勝率排名明細", ""))
        gemini_sim_map = parse_gemini_sim_400m(a_row.get("最後400米走位推演", ""))

        q_res = None
        q_by_hno = {}
        try:
            inferred_tac = infer_tactical_overrides_from_ai_row(a_row, active_cards)
            q_res = analyze_race_quant(
                race_no=rno,
                r_cards=active_cards,
                horse_map=horse_rows,
                runs_by_hid=runs_by_hid,
                trials_by_hid=trials_by_hid,
                std_lookup=std_lookup,
                weather_row=w_latest,
                odds_row=o_row,
                postmortem_rows=post_rows,
                target_date=target_date,
                tactical_overrides=inferred_tac,
            )
            q_by_hno = {str(x["hno"]): x for x in q_res["ranked_runners"]}
        except Exception as e:
            print(f"[警告] 第 {rno} 場 2D 物理模擬略過 ({e})")

        fb_prob_map, fb_sim_map = fallback_simulate_and_rank(
            r_cards=active_cards, runs_by_hid=runs_by_hid, trials_by_hid=trials_by_hid,
            focus_map=focus_map, win_map=win_map, dist=dist, course_code=course_label,
            pace_tag=pace_tag, std_400=std_400, wind_kmh=wind_kmh, going=going_str
        )
        if q_res and not gemini_prob_map:
            fb_prob_map = {**fb_prob_map, **parse_win_prob_ranks(q_res["q_col_str"])}
        if q_res and not gemini_sim_map:
            fb_sim_map = {**fb_sim_map, **parse_gemini_sim_400m(q_res["r_col_str"])}

        final_prob_map = {**fb_prob_map, **gemini_prob_map}
        final_sim_map = {**fb_sim_map, **gemini_sim_map}

        runners_ui = []
        for rc in active_cards:
            hno = str(rc.get("馬號", "")).strip()
            hid = rc.get("horse_id", "")
            hprof = horse_rows.get(hid, {})
            imp = hprof.get("進口類別(PP/PPG)", "")
            role_tag, role_note = focus_map.get(hno, ("一般", ""))
            p_info = final_prob_map.get(hno, {})

            q_item = q_by_hno.get(hno)
            trip_physics = None
            if q_item and q_item.get("trip_sim"):
                ts = q_item["trip_sim"]
                trip_physics = {
                    "avg_last400": ts["avg_last400"],
                    "raw_best_last400": ts.get("raw_best_last400"),
                    "avg_speed_kmh": ts["avg_speed_kmh"],
                    "norm_avg_last400": ts["norm_avg_last400"],
                    "norm_best_last400": ts.get("norm_best_last400"),
                    "adj_last400": ts.get("adj_last400"),
                    "pace_adj_sec": ts.get("pace_adj_sec", 0.0),
                    "boxed_in_pct": ts["boxed_in_pct"],
                    "wide_trip_pct": ts["wide_trip_pct"],
                    "clean_trip_pct": ts["clean_trip_pct"],
                    "extra_dist_m": ts["extra_dist_m"],
                    "extra_dist_sec": ts["extra_dist_sec"],
                    "traffic_delay_sec": ts["traffic_delay_sec"],
                    "nominal_extra_dist_sec": ts.get("nominal_extra_dist_sec", 0.0),
                    "nominal_traffic_delay": ts.get("nominal_traffic_delay", 0.0),
                    "trip_loss_sec": ts["trip_loss_sec"],
                    "mc_win_pct": ts["mc_win_pct"],
                    "mc_top2_pct": ts["mc_top2_pct"],
                    "mc_top3_pct": ts["mc_top3_pct"],
                    "style": ts.get("style", ""),
                    "is_boxed_nominal": bool(ts.get("is_boxed_nominal", False)),
                    "horse_ahead": ts.get("horse_ahead"),
                    "outer_blocker": ts.get("outer_blocker"),
                    "tactic": ts["tactic"],
                }

            h_runs_list = runs_by_hid.get(hid, [])
            wt_metrics = compute_weight_metrics(rc.get("負磅"), rc.get("騎師", ""), h_runs_list)
            wt_badge = f"{wt_metrics['actual_weight']}磅"
            wt_tags = []
            if wt_metrics["claim"] > 0:
                wt_tags.append(f"減{wt_metrics['claim']}")
            if wt_metrics["delta_vs_last"] is not None and wt_metrics["delta_vs_last"] != 0:
                s_sign = "+" if wt_metrics["delta_vs_last"] > 0 else ""
                wt_tags.append(f"{s_sign}{wt_metrics['delta_vs_last']}")
            if wt_tags:
                wt_badge += f"({'/'.join(wt_tags)})"

            h_trials_list = trials_by_hid.get(hid, [])
            last4_runs_brief = [
                f"{r.get('日期','')} {r.get('馬場跑道','')}{r.get('途程','')}m {r.get('班次','')} "
                f"名次:{r.get('名次','')}({r.get('掛牌','')}/*{r.get('場次','')}場) "
                f"檔:{r.get('檔位','')} 實負:{r.get('實際負磅','')} 獨贏:{r.get('獨贏賠率','')} "
                f"走位:{r.get('沿途走位','')} 時間:{r.get('完成時間','')} "
                f"末400:{r.get('末400秒數','-')}s(差{r.get('餘勢加速差','-')}s/排{r.get('同場末400排名','-')}) "
                f"配備:{r.get('配備','-')} 事件:{str(r.get('競賽事件/備註',''))[:50]}"
                for r in h_runs_list[:4]
            ]
            trials_brief = [
                f"{t.get('試閘日期','')} {t.get('場地與跑道','')} {str(t.get('試閘詳情(組別/騎師/途程/時間)',''))[:60]} 配備:{t.get('配備','-')}"
                for t in h_trials_list[:2]
            ]
            gemini_brief = {
                "age_origin": hprof.get("出生地/馬齡", ""),
                "pedigree": f"父:{hprof.get('父系','-')}｜母:{hprof.get('母系','-')}｜外祖父:{hprof.get('外祖父','-')}",
                "rating_trend": f"現時{hprof.get('現時評分','-')}分(季初{hprof.get('季初評分','-')}分)",
                "draw_shift": f"原檔{rc.get('原排檔','-')}->實檔{rc.get('實質檔位','-')}",
                "weight_detail": wt_metrics["summary"],
                "records": (
                    f"總:{hprof.get('本會總賽績','-')}｜季:{hprof.get('本季賽績','-')}｜"
                    f"同程:{rc.get('同程戰績','-')}｜同場程:{rc.get('同場同程戰績','-')}｜同班:{rc.get('同級別戰績','-')}｜"
                    f"好:{hprof.get('好地戰績','-')}｜快:{hprof.get('快地戰績','-')}｜黏:{hprof.get('黏地戰績','-')}｜泥:{hprof.get('泥地戰績','-')}｜"
                    f"同騎:{rc.get('同騎戰績','-')}｜騎練:{rc.get('同騎練戰績','-')}｜久休:{hprof.get('久休復出戰績','-')}"
                ),
                "special_factors": rc.get("特別因素", ""),
                "vet_summary": rc.get("獸醫摘要", ""),
                "runs": last4_runs_brief,
                "trials": trials_brief,
                "trip_physics": trip_physics,
            }

            runners_ui.append({
                "no": safe_int(hno, 0),
                "brand": rc.get("烙號", ""),
                "name": rc.get("馬名", ""),
                "import_type": imp,
                "rating": safe_int(hprof.get("現時評分"), ""),
                "draw": safe_int(rc.get("實質檔位"), ""),
                "weight": wt_metrics["actual_weight"],
                "allocated_weight": wt_metrics["allocated_weight"],
                "weight_delta": wt_metrics["delta_vs_last"],
                "weight_label": wt_badge,
                "jockey": rc.get("騎師", ""),
                "trainer": hprof.get("練馬師", ""),
                "gear": rc.get("配備", "") or "-",
                "jockey_trial": rc.get("騎師親試", ""),
                "fast_work": safe_int(rc.get("晨操14日快操"), 0),
                "vet_note": rc.get("獸醫摘要", ""),
                "win": safe_float(win_map.get(hno)),
                "pla": safe_float(pla_map.get(hno)),
                "form": format_runner_form(h_runs_list, h_trials_list, imp, rc.get("同場同程戰績", "")),
                "role_tag": role_tag,
                "role_note": role_note,
                "ai_win_rank": p_info.get("ai_win_rank"),
                "ai_win_prob": p_info.get("ai_win_prob"),
                "sim_400m": final_sim_map.get(hno),
                "trip_physics": trip_physics,
                "gemini_brief": gemini_brief,
            })

        physics_summary = None
        if q_res and q_res.get("mc_summary"):
            geom = q_res.get("geometry") or {}
            physics_summary = {
                **q_res["mc_summary"],
                "pace_regime": q_res["pace_regime"],
                "pace_tag": q_res.get("pace_tag", ""),
                "lone_speed_mode": bool(q_res.get("lone_speed_mode", False)),
                "geometry": {
                    "venue_type": geom.get("venue_type", ""),
                    "rail_code": geom.get("rail_code", ""),
                    "worked_back": bool(geom.get("worked_back", False)),
                    "width_m": geom.get("width_m"),
                    "straight_m": geom.get("straight_m"),
                    "geometry_tag": geom.get("geometry_tag", ""),
                } if geom else None,
            }

        races_output.append({
            "race_no": rno,
            "course": course_label,
            "distance": dist,
            "race_class": r_class,
            "std_final_400": std_400,
            "runners_count": len(runners_ui),
            "top3_win": o_row.get("前3熱門(獨贏)", "尚未開盤"),
            "steam_alert": o_row.get("熱門變動與落飛提示", "基準快照"),
            "odds_url": o_row.get("來源URL", f"https://bet.hkjc.com/ch/racing/wpq/{target_date.replace('/', '-')}/{course_code}/{rno}"),
            "status": raw_status,
            "status_label": a_row.get("判定標籤") or ("⏳ 待 Gemini 排程寫入分析" if not a_row else "🔴 維持 PASS 觀望"),
            "pace_tag": pace_tag,
            "geometry_tag": a_row.get("場地幾何標籤") or course_label,
            "script_tag": a_row.get("觸發劇本") or "預設 PASS 觀望中",
            "bet_mode": a_row.get("建議投注陣式") or "完全忍手不下注 (PASS)",
            "bet_combo": bet_combo,
            "pool_math": a_row.get("彩池數學與實賠檢核") or "待寫入 Q/PQ 實賠底線檢核",
            "pq_switch": a_row.get("動態PQ開關") or "關閉",
            "reasons": reasons_list,
            "da_fav_solid": da1,
            "da_upset_risk": da2,
            "qin_top": qin_top,
            "qpl_top": qpl_top,
            "qin_all": qin_all_map,
            "qpl_all": qpl_all_map,
            "physics_summary": physics_summary,
            "official_result": official_result,
            "scratched_runners": scratched_runners,
            "runners": runners_ui
        })

    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    ai_badge_txt = f"Gemini 推演：{latest_ai_time} HKT" if latest_ai_time else f"同步時間：{now_hkt}"
    key_data_latest = max(
        [t for t in (latest_odds_time, latest_weather_time, latest_profile_time) if t],
        default=""
    )
    bias_info = parse_inday_bias_state(post_rows, target_date, 99)
    raw_rail_meta = w_latest.get("跑道及天氣備註", course_label).split("｜")[0].replace("賽道:", "").strip()
    if has_turf_race and has_awt_race and "草地" not in raw_rail_meta:
        turf_sample = next((c.get("馬場欄位", "沙田草地") for c in today_cards if not is_awt_track(c.get("馬場欄位", ""))), "沙田草地")
        raw_rail_meta = f"{turf_sample} + 全天候跑道"

    dashboard_payload = {
        "meta": {
            "race_date": target_date,
            "venue_label": f"{venue_cn}賽事 · 賽事深度分析師 v6.4 全雲端自動版",
            "rail": raw_rail_meta,
            "going": going_str,
            "wind": wind_str,
            "wind_kmh": wind_kmh,
            "wind_grade": wind_grade_clean,
            "weather_summary": w_latest.get("降雨量與天氣", "--"),
            "track_bias": bias_info if bias_info.get("source_race") else None,
            "updated_at": ai_badge_txt,
            "ai_updated_at": f"{latest_ai_time} HKT" if latest_ai_time else "--",
            "key_data_updated_at": f"{key_data_latest} HKT" if key_data_latest else "--",
            "odds_updated_at": f"{latest_odds_time} HKT" if latest_odds_time else "--",
            "weather_updated_at": f"{latest_weather_time} HKT" if latest_weather_time else "--",
            "card_updated_at": f"{latest_profile_time} HKT" if latest_profile_time else "--",
            "json_built_at": now_hkt,
            "db_stats": f"馬匹檔案 {len(horse_rows)} 匹 · 歷季賽績 {len(all_runs)} 筆 · 試閘明細 {len(all_trials)} 筆 · 已完成 AI 分析 {len(ai_by_race)}/{len(race_nos)} 場"
        },
        "races": races_output
    }

    with open("dashboard_data.json", "w", encoding="utf-8") as f:
        json.dump(dashboard_payload, f, ensure_ascii=False, indent=2)

    print(f"dashboard_data.json 更新完成：共 {len(races_output)} 場（關鍵數據更新：{key_data_latest} HKT｜Gemini 推演：{latest_ai_time} HKT）。")


if __name__ == "__main__":
    main()

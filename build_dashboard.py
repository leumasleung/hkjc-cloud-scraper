from datetime import datetime, timezone, timedelta
import json
import math
import os
import re

import google.auth
import gspread
from gspread.utils import rowcol_to_a1

HKT = timezone(timedelta(hours=8))

AI_SHEET_TITLE = "AI場次分析建議"
AI_HEADERS = [
    "ai_uid", "賽日", "場次", "更新時間(HKT)", "出擊判定", "判定標籤",
    "場地幾何標籤", "步速預判標籤", "觸發劇本", "建議投注陣式", "建議投注組合",
    "彩池數學與實賠檢核", "動態PQ開關", "核心推演理據", "魔鬼代言人自檢", "焦點馬定位明細"
]


def safe_int(val, default=""):
    s = str(val or "").strip()
    return int(s) if s.isdigit() else default


def safe_float(val, default=None):
    s = str(val or "").strip()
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

    # 確保「AI場次分析建議」工作表與 16 欄標題已建立
    titles = {ws.title: ws for ws in ss.worksheets()}
    if AI_SHEET_TITLE not in titles:
        ws = ss.add_worksheet(title=AI_SHEET_TITLE, rows=500, cols=len(AI_HEADERS))
        ws.update(values=[AI_HEADERS], range_name=f"A1:{rowcol_to_a1(1, len(AI_HEADERS))}")
    else:
        ws = titles[AI_SHEET_TITLE]
        if ws.row_values(1) != AI_HEADERS:
            ws.update(values=[AI_HEADERS], range_name=f"A1:{rowcol_to_a1(1, len(AI_HEADERS))}")
    return ss


def sheet_to_records(ss, title: str) -> list:
    try:
        ws = ss.worksheet(title)
        vals = ws.get_all_values()
        if len(vals) < 2:
            return []
        headers = vals[0]
        records = []
        for row in vals[1:]:
            if not any(str(c).strip() for c in row):
                continue
            rec = {headers[i].strip(): (row[i].strip() if i < len(row) else "") for i in range(len(headers)) if headers[i].strip()}
            records.append(rec)
        return records
    except Exception as e:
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
    is_awt = "AWT" in course_code or "泥" in course_code
    is_hv = "HV" in course_code
    for row in std_rows:
        try:
            r_dist = safe_int(row.get("途程"), 0)
            r_cls = row.get("班次", "").strip()
            track = row.get("馬場跑道", "")
            track_match = (
                (is_awt and "全天候" in track)
                or (is_hv and not is_awt and "跑馬地" in track)
                or (not is_hv and not is_awt and "沙田草地" in track)
            )
            if track_match and r_dist == dist and r_cls == r_class:
                s400 = safe_float(row.get("標準末400秒數"))
                if s400 and 20.0 <= s400 <= 27.0:
                    return s400
        except Exception:
            continue

    base_map = {
        1000: 22.55,
        1200: 22.75,
        1400: 22.90,
        1600: 23.15,
        1650: 23.25,
        1800: 23.40,
        2000: 23.60,
        2200: 23.75,
        2400: 23.90,
    }
    base = base_map.get(dist, 23.00)
    if is_awt:
        base += 0.35
    if any(k in r_class for k in ("一級賽", "二級賽", "三級賽", "G1", "G2", "G3", "第一班")):
        base -= 0.30
    elif "第五班" in r_class:
        base += 0.25
    return round(base, 2)


def parse_wind_speed(wind_str: str) -> float:
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*km/h", str(wind_str or ""), flags=re.I)]
    return nums[0] if nums else 15.0


def simulate_race_400m(
    r_cards: list,
    horse_rows: dict,
    runs_by_hid: dict,
    trials_by_hid: dict,
    focus_map: dict,
    dist: int,
    course_code: str,
    pace_tag: str,
    std_400: float,
    wind_kmh: float,
    going: str
) -> dict:
    """
    基於 7 表歷史分段（末400/末200/餘勢加速差/沿途走位）、實質檔位、配備與風速，
    推算每駒由 400m 入直路至終點之縱向馬位、橫向疊數走線與兩段時速。
    座標系統：
      - 跑向：右跑去左（x=400 為右側 400m 柱，x=200 為中段 200m 柱，x=0 為左側終點線）。
      - 橫向：lane=1.0 為上方內欄，lane=6.5~7.0 為下方看台外欄（沙田 1000m 直路賽外欄為下方黃金通道）。
    """
    is_fast_pace = any(k in str(pace_tag) for k in ("偏快", "互燒", "快步速", "消耗"))
    is_slow_pace = any(k in str(pace_tag) for k in ("偏慢", "慢步速", "單頭", "踱步"))
    is_awt = "AWT" in course_code or "泥" in course_code
    is_hv = "HV" in course_code
    is_st_1000 = (not is_awt) and (not is_hv) and (dist == 1000)
    is_soft = any(k in str(going) for k in ("黏", "軟", "爛"))

    raw_runners = []
    for rc in r_cards:
        hno = str(rc.get("馬號", "")).strip()
        hid = rc.get("horse_id", "")
        h_runs = runs_by_hid.get(hid, [])
        h_trials = trials_by_hid.get(hid, [])

        draw = safe_int(rc.get("實質檔位"), 7)
        if not isinstance(draw, int):
            draw = 7
        weight = safe_int(rc.get("負磅"), 124)
        if not isinstance(weight, int):
            weight = 124
        gear = str(rc.get("配備", "") or "")
        jockey_trial = str(rc.get("騎師親試", "")).strip()
        role_tag, _ = focus_map.get(hno, ("一般", ""))

        # 1. 推算 400m 處之縱向排位傾向
        call_400_scores = []
        weights_seq = [0.50, 0.25, 0.15, 0.10]
        for idx, run in enumerate(h_runs[:4]):
            pos_str = str(run.get("沿途走位", "")).strip()
            tokens = [int(x) for x in pos_str.split() if x.isdigit()]
            if tokens:
                c400 = tokens[-2] if len(tokens) >= 2 else tokens[0]
                call_400_scores.append((c400, weights_seq[idx]))

        if call_400_scores:
            w_sum = sum(w for _, w in call_400_scores)
            pace_rank_raw = sum(v * w for v, w in call_400_scores) / w_sum
        else:
            pace_rank_raw = 3.5 + (draw - 1) * 0.42
            if h_trials:
                t_detail = str(h_trials[0].get("試閘詳情(組別/騎師/途程/時間)", ""))
                if any(k in t_detail for k in ("放頭", "領放", "前領")):
                    pace_rank_raw = 2.0

        if any(g in gear for g in ("B1", "BO1", "CP1", "PC1")):
            pace_rank_raw -= 1.5
        elif "B-" in gear:
            pace_rank_raw += 1.2

        if is_st_1000:
            if draw >= 10:
                pace_rank_raw -= 0.55
        else:
            if draw <= 3:
                pace_rank_raw -= 0.45
            elif draw >= 10:
                pace_rank_raw += 0.45

        # 2. 提取歷史末 400m / 末 200m 秒數
        split_candidates = []
        for run in h_runs[:6]:
            t400 = safe_float(run.get("末400秒數"))
            t200 = safe_float(run.get("末200秒數"))
            r_dist = safe_int(run.get("途程"), dist)
            if t400 and 20.5 <= t400 <= 26.5:
                dist_adj = (dist - r_dist) * 0.00045 if isinstance(r_dist, int) and r_dist > 0 else 0.0
                adj_t400 = t400 + dist_adj
                if t200 and 10.0 <= t200 <= 14.2:
                    adj_t200 = t200 + dist_adj * 0.55
                else:
                    acc_diff = safe_float(run.get("餘勢加速差"), 0.25)
                    adj_t200 = adj_t400 * 0.5 + acc_diff * 0.5
                split_candidates.append((adj_t400, adj_t200))

        if split_candidates:
            split_candidates.sort(key=lambda x: x[0])
            top_k = split_candidates[:2]
            base_t400 = sum(x[0] for x in top_k) / len(top_k)
            base_t200 = sum(x[1] for x in top_k) / len(top_k)
        else:
            base_t400 = std_400 + (0.10 if jockey_trial == "是" else 0.28)
            base_t200 = base_t400 * 0.506

        raw_runners.append({
            "hno": hno,
            "draw": draw,
            "weight": weight,
            "gear": gear,
            "jockey_trial": jockey_trial,
            "role_tag": role_tag,
            "pace_rank_raw": pace_rank_raw,
            "base_t400": base_t400,
            "base_t200": base_t200,
        })

    raw_runners.sort(key=lambda x: (x["pace_rank_raw"], x["draw"]))
    spread_factor = 0.85 if is_fast_pace else (0.58 if is_slow_pace else 0.72)

    sim_items = []
    for idx, item in enumerate(raw_runners):
        if idx == 0:
            pos_400m_lengths = 0.0
        else:
            gap = max(0.35, (item["pace_rank_raw"] - raw_runners[idx - 1]["pace_rank_raw"]) * spread_factor)
            gap = min(gap, 1.35)
            pos_400m_lengths = round(sim_items[-1]["pos_400m_lengths"] + gap, 2)

        draw = item["draw"]
        # 3. 橫向疊數走線（1.0 = 上方內欄，6.8 = 下方外欄）
        if is_st_1000:
            # 沙田 1000m 直路賽：看台外欄（下方 6.0-6.8 疊）為黃金跑道
            if draw >= 10:
                lane_400, lane_200, lane_finish = 6.5, 6.7, 6.8
                tactic = f"{draw}檔緊貼下方外欄黃金通道"
            elif draw >= 6:
                lane_400, lane_200, lane_finish = 4.5, 5.4, 5.9
                tactic = f"{draw}檔中檔靠向下外欄衝刺"
            else:
                lane_400, lane_200, lane_finish = 1.6, 2.8, 3.8
                tactic = f"{draw}檔上方內欄較蝕 · 斜切尋遮擋"
        elif pos_400m_lengths <= 1.2:
            if draw <= 6:
                lane_400, lane_200, lane_finish = 1.0, 1.0, 1.1
                tactic = "貼上方內欄領放省位"
            else:
                lane_400, lane_200, lane_finish = 1.8, 1.6, 1.8
                tactic = "外檔切入二疊跟領"
        elif pos_400m_lengths <= 4.2:
            if draw <= 4:
                lane_400, lane_200, lane_finish = 1.2, 2.0, 2.3
                tactic = f"{draw}檔黃金包廂 → 250m 移出望空"
            elif draw <= 8:
                lane_400, lane_200, lane_finish = 2.4, 2.8, 3.2
                tactic = "中疊有遮擋跟前衝刺"
            else:
                lane_400, lane_200, lane_finish = 3.6, 4.2, 4.6
                tactic = f"外檔({draw}檔)三四疊蝕位"
        else:
            if draw <= 4:
                lane_400, lane_200, lane_finish = 1.4, 3.0, 4.2
                tactic = "內欄留後 → 直路拉出中檔"
            elif draw <= 9:
                lane_400, lane_200, lane_finish = 2.5, 3.8, 4.8
                tactic = "二三疊遮擋 → 外疊衝刺"
            else:
                lane_400, lane_200, lane_finish = 3.8, 5.2, 6.2
                tactic = f"外檔({draw}檔)大外疊追趕"

        if is_awt and lane_400 <= 1.5 and pos_400m_lengths > 1.5:
            tactic += " (泥地內欄受泥頭)"

        t_400_200 = max(9.8, item["base_t400"] - item["base_t200"])
        t_200_0 = max(10.0, item["base_t200"])

        dl1 = abs(lane_200 - lane_400)
        dl2 = abs(lane_finish - lane_200)
        if is_st_1000:
            # 1000m 外欄更快，上方內欄較慢
            extra_m1 = (math.hypot(200.0, dl1 * 1.1) - 200.0) + max(0.0, 5.5 - lane_400) * 0.28
            extra_m2 = (math.hypot(200.0, dl2 * 1.1) - 200.0) + max(0.0, 5.8 - lane_finish) * 0.32
        else:
            extra_m1 = (math.hypot(200.0, dl1 * 1.35) - 200.0) + max(0.0, lane_400 - 2.2) * 0.35
            extra_m2 = (math.hypot(200.0, dl2 * 1.35) - 200.0) + max(0.0, lane_finish - 2.5) * 0.45

        wt_delta = (item["weight"] - 124) * 0.0055
        t_400_200 += wt_delta
        t_200_0 += wt_delta * 1.15

        if wind_kmh >= 30.0:
            wind_scale = min(1.5, (wind_kmh - 25.0) / 25.0)
            if not is_st_1000:
                if lane_400 >= 3.2:
                    t_400_200 += 0.07 * wind_scale
                if lane_finish >= 3.8 or pos_400m_lengths <= 0.8:
                    t_200_0 += 0.09 * wind_scale
                elif lane_400 <= 2.2 and 1.2 <= pos_400m_lengths <= 4.5:
                    t_200_0 -= 0.04 * wind_scale

        if is_awt and lane_400 <= 1.6 and pos_400m_lengths >= 1.8:
            t_400_200 += 0.14
            t_200_0 += 0.14

        if is_soft and lane_finish <= 1.5:
            t_200_0 += 0.08

        if is_fast_pace:
            if pos_400m_lengths <= 1.2:
                t_200_0 += 0.24
            elif pos_400m_lengths >= 4.5:
                t_200_0 -= 0.09
        elif is_slow_pace:
            if pos_400m_lengths <= 1.2:
                t_200_0 -= 0.16
            elif pos_400m_lengths >= 4.5:
                t_200_0 += 0.10

        if item["jockey_trial"] == "是":
            t_200_0 -= 0.05
        if "TT1" in item["gear"]:
            t_200_0 -= 0.04

        v1_mps = 200.0 / t_400_200
        v2_mps = 200.0 / t_200_0

        x0 = 400.0 + pos_400m_lengths * 2.4
        dist_phase1 = (x0 - 200.0) + extra_m1
        dist_phase2 = 200.0 + extra_m2

        t_200m = dist_phase1 / v1_mps
        t_finish = t_200m + dist_phase2 / v2_mps

        sim_items.append({
            "hno": item["hno"],
            "pos_400m_lengths": pos_400m_lengths,
            "x0": round(x0, 2),
            "lane_400": round(lane_400, 2),
            "lane_200": round(lane_200, 2),
            "lane_finish": round(lane_finish, 2),
            "v1_kmh": round(v1_mps * 3.6, 1),
            "v2_kmh": round(v2_mps * 3.6, 1),
            "t_200m": round(t_200m, 2),
            "t_finish": round(t_finish, 2),
            "tactic_note": tactic
        })

    ranked = sorted(sim_items, key=lambda x: x["t_finish"])
    win_t = ranked[0]["t_finish"] if ranked else 22.8
    win_v2_mps = (ranked[0]["v2_kmh"] / 3.6) if ranked else 17.5

    result_map = {}
    for rank_idx, s in enumerate(ranked, start=1):
        margin_l = 0.0 if rank_idx == 1 else round(((s["t_finish"] - win_t) * win_v2_mps) / 2.4, 2)
        s["sim_rank"] = rank_idx
        s["margin_lengths"] = margin_l
        result_map[s["hno"]] = s

    return result_map


def main():
    ss = connect_sheets()
    card_rows = sheet_to_records(ss, "當日排位與晨操")
    if not card_rows:
        print("《當日排位與晨操》尚無資料，跳過產出 dashboard_data.json。")
        return

    target_date = card_rows[0].get("賽日", "").strip()
    today_cards = [r for r in card_rows if r.get("賽日", "").strip() == target_date]

    horse_rows = {r["horse_id"]: r for r in sheet_to_records(ss, "馬匹檔案") if r.get("horse_id")}
    all_runs = sheet_to_records(ss, "歷季賽績庫")
    all_trials = sheet_to_records(ss, "試閘明細庫")
    std_rows = sheet_to_records(ss, "跑道標準與紀錄時間")
    weather_rows = [r for r in sheet_to_records(ss, "天氣與跑道監測") if r.get("賽日", "").strip() == target_date]
    odds_rows = [r for r in sheet_to_records(ss, "賠率走勢與彩池快照") if r.get("賽日", "").strip() == target_date]
    ai_rows = [r for r in sheet_to_records(ss, AI_SHEET_TITLE) if r.get("賽日", "").strip() == target_date]

    runs_by_hid = {}
    for r in all_runs:
        hid = r.get("horse_id", "")
        if hid:
            runs_by_hid.setdefault(hid, []).append(r)

    trials_by_hid = {}
    for t in all_trials:
        hid = t.get("horse_id", "")
        if hid:
            trials_by_hid.setdefault(hid, []).append(t)

    latest_odds_by_race = {}
    for o in odds_rows:
        try:
            rno = int(o["場次"])
            if rno not in latest_odds_by_race or o.get("擷取時間(HKT)", "") > latest_odds_by_race[rno].get("擷取時間(HKT)", ""):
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

    w_latest = weather_rows[0] if weather_rows else {}
    wind_str = w_latest.get("直路風向風速", "--")
    wind_kmh = parse_wind_speed(wind_str)
    going_str = w_latest.get("草地掛牌", "--")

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
        pla_map = dict(x.split(":", 1) for x in str(o_row.get("位置賠率(PLA)", "")).split(" | ") if ":" in x)
        qin_top = [x for x in str(o_row.get("連贏熱門前15(QIN)", "")).split(" | ") if ":" in x][:10]
        qpl_top = [x for x in str(o_row.get("位置Q熱門前15(QPL)", "")).split(" | ") if ":" in x][:10]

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
        std_400 = get_std_final_400(std_rows, course_label, dist, r_class)
        sim_map = simulate_race_400m(
            r_cards=r_cards,
            horse_rows=horse_rows,
            runs_by_hid=runs_by_hid,
            trials_by_hid=trials_by_hid,
            focus_map=focus_map,
            dist=dist,
            course_code=course_label,
            pace_tag=pace_tag,
            std_400=std_400,
            wind_kmh=wind_kmh,
            going=going_str
        )

        runners_ui = []
        for rc in r_cards:
            hno = str(rc.get("馬號", "")).strip()
            hid = rc.get("horse_id", "")
            hprof = horse_rows.get(hid, {})
            imp = hprof.get("進口類別(PP/PPG)", "")
            role_tag, role_note = focus_map.get(hno, ("一般", ""))

            runners_ui.append({
                "no": safe_int(hno, 0),
                "brand": rc.get("烙號", ""),
                "name": rc.get("馬名", ""),
                "import_type": imp,
                "rating": safe_int(hprof.get("現時評分"), ""),
                "draw": safe_int(rc.get("實質檔位"), ""),
                "weight": safe_int(rc.get("負磅"), ""),
                "jockey": rc.get("騎師", ""),
                "trainer": hprof.get("練馬師", ""),
                "gear": rc.get("配備", "") or "-",
                "jockey_trial": rc.get("騎師親試", ""),
                "fast_work": safe_int(rc.get("晨操14日快操"), 0),
                "vet_note": rc.get("獸醫摘要", ""),
                "win": safe_float(win_map.get(hno)),
                "pla": safe_float(pla_map.get(hno)),
                "form": format_runner_form(runs_by_hid.get(hid, []), trials_by_hid.get(hid, []), imp, rc.get("同場同程戰績", "")),
                "role_tag": role_tag,
                "role_note": role_note,
                "sim_400m": sim_map.get(hno)
            })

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
            "bet_combo": a_row.get("建議投注組合") or "待 Gemini 排程任務寫入組合",
            "pool_math": a_row.get("彩池數學與實賠檢核") or "待寫入 Q/PQ 實賠底線檢核",
            "pq_switch": a_row.get("動態PQ開關") or "關閉",
            "reasons": reasons_list,
            "da_fav_solid": da1,
            "da_upset_risk": da2,
            "qin_top": qin_top,
            "qpl_top": qpl_top,
            "runners": runners_ui
        })

    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    ai_badge_txt = f"Gemini 推演：{latest_ai_time} HKT" if latest_ai_time else f"同步時間：{now_hkt}"
    dashboard_payload = {
        "meta": {
            "race_date": target_date,
            "venue_label": f"{venue_cn}賽事 · 賽事深度分析師 v6.1 雲端版",
            "rail": w_latest.get("跑道及天氣備註", course_label).split("｜")[0].replace("賽道:", ""),
            "going": going_str,
            "wind": wind_str,
            "wind_kmh": wind_kmh,
            "wind_grade": w_latest.get("風力強度分級", "微風"),
            "weather_summary": w_latest.get("降雨量與天氣", "--"),
            "updated_at": ai_badge_txt,
            "db_stats": f"馬匹檔案 {len(horse_rows)} 匹 · 歷季賽績 {len(all_runs)} 筆 · 試閘明細 {len(all_trials)} 筆 · 已完成 AI 分析 {len(ai_by_race)}/{len(race_nos)} 場"
        },
        "races": races_output
    }

    with open("dashboard_data.json", "w", encoding="utf-8") as f:
        json.dump(dashboard_payload, f, ensure_ascii=False, indent=2)

    print(f"dashboard_data.json 更新完成：共 {len(races_output)} 場（含 {len(ai_by_race)} 場 Gemini 分析及 400m 運動學模擬）。")


if __name__ == "__main__":
    main()

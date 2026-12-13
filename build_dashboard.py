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
    "彩池數學與實賠檢核", "動態PQ開關", "核心推演理據", "魔鬼代言人自檢", "焦點馬定位明細",
    "AI勝率排名明細", "最後400米走位推演"
]


def safe_int(val, default=""):
    s = str(val or "").strip()
    return int(s) if s.isdigit() else default


def safe_float(val, default=None):
    s = str(val or "").strip().replace("%", "")
    try:
        return float(s)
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
            rec = {
                headers[i].strip(): (row[i].strip() if i < len(row) else "")
                for i in range(len(headers))
                if headers[i].strip()
            }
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
    """解析 Gemini 寫入之 R 欄：'馬號:400m馬位:400m疊:終點疊:末400秒:衝線名次:馬位差:跑線簡評'"""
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

    # 依 sim_rank 校準衝線時間單調遞增，確保視覺衝線次序與 Gemini 預測名次 100% 一致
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
    is_awt = "AWT" in course_code or "泥" in course_code
    is_hv = "HV" in course_code
    for row in std_rows:
        r_dist = safe_int(row.get("途程"), 0)
        r_cls = row.get("班次", "").strip()
        track = row.get("馬場跑道", "")
        track_match = (
            (is_awt and "全天候" in track)
            or (is_hv and not is_awt and "跑馬地" in track)
            or (not is_hv and not is_awt and "沙田草地" in track)
        )
        if track_match and r_dist == dist and r_cls == r_class:
            val = safe_float(row.get("標準末400秒數"), None)
            if val is not None:
                return val
    return 22.8


def main():
    ss = connect_sheets()
    card_rows = sheet_to_records(ss, "當日排位與晨操")
    if not card_rows:
        print("《當日排位與晨操》尚無資料，跳過產出 dashboard_data.json。")
        return

    target_date = card_rows[0]["賽日"].strip()
    today_cards = [r for r in card_rows if r.get("賽日", "").strip() == target_date]

    horse_rows = {r["horse_id"]: r for r in sheet_to_records(ss, "馬匹檔案") if r.get("horse_id")}
    all_runs = sheet_to_records(ss, "歷季賽績庫")
    all_trials = sheet_to_records(ss, "試閘明細庫")
    weather_rows = [r for r in sheet_to_records(ss, "天氣與跑道監測") if r.get("賽日", "").strip() == target_date]
    odds_rows = [r for r in sheet_to_records(ss, "賠率走勢與彩池快照") if r.get("賽日", "").strip() == target_date]
    std_rows = sheet_to_records(ss, "跑道標準與紀錄時間")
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
            if rno not in latest_odds_by_race:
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
    course_code = today_cards[0].get("馬場欄位", "ST").split()[0]
    venue_cn = "跑馬地" if "HV" in course_code else "沙田"

    race_nos = sorted({int(r["場次"]) for r in today_cards if str(r.get("場次", "")).isdigit()})
    races_output = []
    latest_ai_time = ""

    for rno in race_nos:
        r_cards = sorted(
            [r for r in today_cards if int(r["場次"]) == rno],
            key=lambda x: int(x["馬號"])
        )
        dist = int(r_cards[0]["途程"])
        r_class = r_cards[0]["班次"]
        course_label = r_cards[0]["馬場欄位"]
        o_row = latest_odds_by_race.get(rno, {})
        a_row = ai_by_race.get(rno, {})

        if a_row.get("更新時間(HKT)", "") > latest_ai_time:
            latest_ai_time = a_row.get("更新時間(HKT)", "")

        win_map = dict(x.split(":") for x in str(o_row.get("獨贏賠率(WIN)", "")).split(" | ") if ":" in x)
        pla_map = dict(x.split(":") for x in str(o_row.get("位置賠率(PLA)", "")).split(" | ") if ":" in x)
        qin_top = [x for x in str(o_row.get("連贏熱門前15(QIN)", "")).split(" | ") if ":" in x][:10]
        qpl_top = [x for x in str(o_row.get("位置Q熱門前15(QPL)", "")).split(" | ") if ":" in x][:10]

        raw_status = a_row.get("出擊判定", "PASS").upper()
        if raw_status not in ("ACTION", "MICRO", "PASS"):
            raw_status = "PASS"

        focus_map = parse_focus_horses(a_row.get("焦點馬定位明細", ""))
        win_prob_map = parse_win_prob_ranks(a_row.get("AI勝率排名明細", ""))
        sim_400_map = parse_gemini_sim_400m(a_row.get("最後400米走位推演", ""))
        std_final_400 = get_std_final_400(std_rows, course_label, dist, r_class)

        da1, da2 = parse_devils_advocate(a_row.get("魔鬼代言人自檢", ""))
        reasons_raw = a_row.get("核心推演理據", "")
        reasons_list = (
            [x.strip() for x in reasons_raw.replace("\n", "||").split("||") if x.strip()]
            if reasons_raw else ["尚未執行 Gemini 排程分析，請等待定時任務或手動於 Gemini 執行一次分析寫入《AI場次分析建議》。"]
        )

        runners_ui = []
        for rc in r_cards:
            hno = str(rc["馬號"])
            hid = rc["horse_id"]
            hprof = horse_rows.get(hid, {})
            imp = hprof.get("進口類別(PP/PPG)", "")
            role_tag, role_note = focus_map.get(hno, ("一般", ""))
            wp_info = win_prob_map.get(hno, {})

            runners_ui.append({
                "no": int(hno),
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
                "win": float(win_map[hno]) if hno in win_map else None,
                "pla": float(pla_map[hno]) if hno in pla_map else None,
                "ai_win_rank": wp_info.get("ai_win_rank"),
                "ai_win_prob": wp_info.get("ai_win_prob"),
                "form": format_runner_form(runs_by_hid.get(hid, []), trials_by_hid.get(hid, []), imp, rc.get("同場同程戰績", "")),
                "role_tag": role_tag,
                "role_note": role_note
            })

        races_output.append({
            "race_no": rno,
            "course": course_label,
            "distance": dist,
            "race_class": r_class,
            "runners_count": len(runners_ui),
            "std_final_400": std_final_400,
            "top3_win": o_row.get("前3熱門(獨贏)", "尚未開盤"),
            "steam_alert": o_row.get("熱門變動與落飛提示", "基準快照"),
            "odds_url": o_row.get("來源URL", f"https://bet.hkjc.com/ch/racing/wpq/{target_date.replace('/', '-')}/{course_code}/{rno}"),
            "status": raw_status,
            "status_label": a_row.get("判定標籤") or ("⏳ 待 Gemini 排程寫入分析" if not a_row else "🔴 維持 PASS 觀望"),
            "pace_tag": a_row.get("步速預判標籤") or f"{dist}m · 待分析",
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
            "sim_400m": sim_400_map,
            "runners": runners_ui
        })

    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    ai_badge_txt = f"Gemini 推演：{latest_ai_time} HKT" if latest_ai_time else f"同步時間：{now_hkt}"
    dashboard_payload = {
        "meta": {
            "race_date": target_date,
            "venue_label": f"{venue_cn}賽事 · 賽事深度分析師 v6.1 雲端版",
            "rail": w_latest.get("跑道及天氣備註", course_label).split("｜")[0].replace("賽道:", ""),
            "going": w_latest.get("草地掛牌", "--"),
            "wind": w_latest.get("直路風向風速", "--"),
            "wind_grade": w_latest.get("風力強度分級", "微風"),
            "weather_summary": w_latest.get("降雨量與天氣", "--"),
            "updated_at": ai_badge_txt,
            "db_stats": f"馬匹檔案 {len(horse_rows)} 匹 · 歷季賽績 {len(all_runs)} 筆 · 試閘明細 {len(all_trials)} 筆 · 已完成 AI 分析 {len(ai_by_race)}/{len(race_nos)} 場"
        },
        "races": races_output
    }

    with open("dashboard_data.json", "w", encoding="utf-8") as f:
        json.dump(dashboard_payload, f, ensure_ascii=False, indent=2)

    print(f"dashboard_data.json 更新完成：共 {len(races_output)} 場（含 {len(ai_by_race)} 場 Gemini 分析）。")


if __name__ == "__main__":
    main()

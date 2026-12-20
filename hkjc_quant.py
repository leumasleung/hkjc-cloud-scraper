"""HKJC v6.4 雲端確定性量化與物理模擬引擎 (hkjc_quant.py)。

負責在呼叫 Gemini API 前，將《HKJC賽馬資料庫》8 張輸入表的原始資料精算為零算術誤差的量化指標：
1. 見習騎師減磅解析與動態 +-磅（對比上仗實際負磅 & 最近贏馬實際負磅）
2. 萬用戰績字串解析（兼容 44(1-3-6-5-29) / 3-3-7-53 / 單一整數）
3. 場地移欄、向後移欄（Worked Back）與全天候泥地（AWT）幾何參數提取
4. 沿途走位跑法量化、配備催化（B1/CP1/B-/TT1）、慢閘與受阻平反事件識別
5. 步速標準化 Base_Last400 + 物理總耗時 T_total -> Softmax AI勝率%（嚴格總和 100%）
6. QIN_ALL / QPL_ALL 彩池實賠檢核、單邊檔位集中強制自檢、以及場中滾動覆盤統計（⚪/🟡/🔴）
"""

from __future__ import annotations

import math
import re
from statistics import median
from typing import Any

VALID_CLAIMS = {2, 3, 5, 7, 10}

CLASS_RANK_MAP = {
    "一級賽": 1.0,
    "二級賽": 1.2,
    "三級賽": 1.4,
    "G1": 1.0,
    "G2": 1.2,
    "G3": 1.4,
    "分級賽": 1.3,
    "四歲馬經典賽事": 1.5,
    "第一班": 1.8,
    "第二班": 2.0,
    "第三班": 3.0,
    "第四班": 4.0,
    "第五班": 5.0,
    "新馬賽": 4.5,
}

# 跑道幾何字典：(闊度m, 直路m, 是否向後移欄, 幾何簡述)
ST_TURF_RAILS = {
    "A": (30.5, 430, False, "沙田A欄(闊30.5m/直路430m)：全闊最公平，各檔位與跑法均衡"),
    "A+2": (28.5, 430, False, "沙田A+2欄(闊28.5m/直路430m)：內側2m保護草帶，早段微利1-2疊，耗損後中疊可追"),
    "A+3": (27.5, 430, False, "沙田A+3欄(闊27.5m/直路430m)：早段利1-2疊慳位，惟尾場或雨戰常外移至2-4疊望空帶"),
    "B": (26.0, 430, False, "沙田B欄(闊26.0m/直路430m)：轉彎外疊無遮擋成本上升，利有遮擋靈活走位馬"),
    "B+2": (24.0, 430, False, "沙田B+2欄(闊24.0m/直路430m)：空間收緊，早段利貼欄與前列遮擋，快步速中疊仍可追"),
    "C": (21.3, 430, False, "沙田C欄(闊21.3m/直路430m)：窄欄忌全程三疊無遮擋，利前列及二疊遮擋"),
    "C+3": (18.3, 430, False, "沙田C+3欄(闊18.3m/直路430m)：最窄配置彎急易塞，利早段省位，惟快步速互燒中疊可破局"),
    "NA": (30.5, 380, False, "沙田NA短直路特殊欄：直路較短，偏利早段佔位並依賴場中覆盤"),
    "NA+2": (28.5, 380, False, "沙田NA+2短直路特殊欄：直路較短，偏利早段佔位並依賴場中覆盤"),
    "NB": (26.0, 380, False, "沙田NB短直路特殊欄：直路較短且收窄，偏利前中列省位"),
    "NB+2": (24.0, 380, False, "沙田NB+2短直路特殊欄：直路較短且收窄，偏利前中列省位"),
}

HV_TURF_RAILS = {
    "A": (30.5, 312, False, "谷草A欄(闊30.5m/直路312m)：最寬闊配置，步速正常偏快時二三疊遮擋後追有空間"),
    "A+2": (28.5, 310, False, "谷草A+2向外移欄(闊28.5m/直路310m)：早段利內側省位跟前，中後段留意耗損外移"),
    "B": (26.5, 338, True, "谷草B欄向後移欄(闊26.5m/直路338m)：直路延長26m，二疊遮擋出彎移出中外疊衝刺極具威脅"),
    "B+2": (24.5, 338, True, "谷草B+2向外+向後移欄(闊24.5m/直路338m)：兼具保護草帶與338m長直路，忌硬鎖內檔"),
    "B+3": (23.5, 338, True, "谷草B+3向外+向後移欄(闊23.5m/直路338m)：彎窄忌三疊無遮擋，但338m直路容許遮擋馬移出反撲"),
    "C": (22.5, 334, True, "谷草C欄向後移欄(闊22.5m/直路334m)：直路較A欄長22m，壓地或內欄擠塞時外中檔二疊遮擋常勝，嚴禁硬鎖1-4檔"),
    "C+3": (19.5, 335, True, "谷草C+3向外+向後移欄(闊19.5m/直路335m)：最窄向後移欄，利省位與內欄空檔，惟快步速中外疊仍可追"),
}


def safe_int(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    m = re.match(r"^-?\d+$", s)
    if m:
        return int(s)
    digits = re.sub(r"[^\d-]", "", s)
    try:
        return int(digits) if digits and digits != "-" else default
    except ValueError:
        return default


def safe_float(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    s = str(val).strip().replace("%", "")
    if not s or s in ("-", "--", "---"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def norm_date(val: Any) -> str:
    """統一日期為 YYYY/MM/DD，兼容 YYYY-MM-DD、YYYY/M/D 及 DD/MM/YYYY。"""
    if val is None:
        return ""
    s = str(val).strip()
    m_ymd = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m_ymd:
        return f"{int(m_ymd.group(1)):04d}/{int(m_ymd.group(2)):02d}/{int(m_ymd.group(3)):02d}"
    m_dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})", s)
    if m_dmy:
        return f"{int(m_dmy.group(3)):04d}/{int(m_dmy.group(2)):02d}/{int(m_dmy.group(1)):02d}"
    return ""


def is_awt_track(course_str: str) -> bool:
    s = str(course_str or "").upper()
    return any(k in s for k in ("全天候", "AWT", "泥"))


def is_hv_track(course_str: str) -> bool:
    s = str(course_str or "").upper()
    return (not is_awt_track(s)) and ("HV" in s or "跑馬地" in s or "谷" in s)


def parse_rail_geometry(course_str: str, weather_note: str = "", dist: int = 1200) -> dict:
    """解析場地、移欄代碼、是否向後移欄、跑道闊度與直路長度。"""
    combined = f"{course_str or ''} {weather_note or ''}"
    if is_awt_track(course_str):
        return {
            "venue_type": "ST_AWT",
            "venue_cn": "沙田全天候泥地",
            "rail_code": "AWT",
            "worked_back": False,
            "width_m": 22.8,
            "straight_m": 365,
            "geometry_tag": f"沙田全天候泥地(直路365m)·{dist}m",
            "prior_note": "乾快泥地泥頭飛濺利純放頭或6-12檔外疊望空免食泥；濕慢封地則利貼欄前領",
        }

    hv = is_hv_track(course_str)
    m_rail = re.search(
        r'草地\s*[,，\-－–]?\s*["「『“\']?\s*(N?[ABC](?:\+[23])?)\s*["」』”\']?',
        combined,
        flags=re.I,
    )
    if not m_rail:
        m_rail = re.search(r'\b(NA\+2|NB\+2|NA|NB|[ABC]\+[23])\b', combined, flags=re.I)
    if not m_rail:
        m_rail = re.search(r'["「『“\']([ABC])["」』”\']\s*賽道', combined, flags=re.I)

    rail_code = m_rail.group(1).upper() if m_rail else "A"
    explicit_wb = "向後移欄" in combined

    if hv:
        width_m, straight_m, default_wb, note = HV_TURF_RAILS.get(
            rail_code, (26.5, 334, rail_code != "A", f"谷草{rail_code}欄")
        )
        wb = explicit_wb or default_wb
        wb_txt = "向後移欄" if wb else "常規欄"
        return {
            "venue_type": "HV_TURF",
            "venue_cn": "跑馬地草地",
            "rail_code": rail_code,
            "worked_back": wb,
            "width_m": width_m,
            "straight_m": straight_m,
            "geometry_tag": f"谷草{rail_code}欄({wb_txt}·直路{straight_m}m)",
            "prior_note": note,
        }

    width_m, straight_m, default_wb, note = ST_TURF_RAILS.get(
        rail_code, (26.0, 430, False, f"沙田{rail_code}欄")
    )
    wb = explicit_wb or default_wb
    wb_suffix = "向後移欄·" if wb else ""
    return {
        "venue_type": "ST_TURF",
        "venue_cn": "沙田草地",
        "rail_code": rail_code,
        "worked_back": wb,
        "width_m": width_m,
        "straight_m": straight_m,
        "geometry_tag": f"沙田{rail_code}欄({wb_suffix}闊{width_m}m)",
        "prior_note": note,
    }


def parse_apprentice_claim(jockey_str: str) -> tuple[str, int]:
    """解析騎師字串中的見習減磅，例如 '黃智弘 (-5)' -> ('黃智弘', 5)。"""
    raw = str(jockey_str or "").strip()
    if not raw:
        return ("未知", 0)
    m = re.search(r"\(\s*-\s*(\d{1,2})\s*(?:磅|lbs?)?\s*\)", raw, flags=re.I)
    claim = 0
    if m:
        val = int(m.group(1))
        if val in VALID_CLAIMS:
            claim = val
    clean_name = re.sub(r"\([^)]*\)", "", raw).strip() or raw
    return (clean_name, claim)


def compute_weight_metrics(allocated_weight: Any, jockey_str: str, h_runs: list[dict]) -> dict:
    """計算扣減見習減磅後的實負磅，以及對比上仗與最近贏馬之 +-磅。"""
    jockey_clean, claim = parse_apprentice_claim(jockey_str)
    alloc = safe_int(allocated_weight, 125)
    if not isinstance(alloc, int) or alloc <= 80:
        alloc = 125
    actual = alloc - claim

    last_wt = None
    last_win_wt = None
    for r in h_runs:
        rw = safe_int(r.get("實際負磅"))
        if rw and 95 <= rw <= 145:
            if last_wt is None:
                last_wt = rw
            plc = str(r.get("名次", "")).strip()
            if last_win_wt is None and plc in ("1", "01", "1平", "DH1"):
                last_win_wt = rw

    delta_last = (actual - last_wt) if last_wt is not None else None
    delta_win = (actual - last_win_wt) if last_win_wt is not None else None

    parts = [f"實負{actual}磅"]
    if claim > 0:
        parts.append(f"配{alloc}減{claim}")
    if delta_last is not None:
        sign = "+" if delta_last > 0 else ""
        parts.append(f"比上仗{sign}{delta_last}磅")
    if delta_win is not None:
        sign = "+" if delta_win > 0 else ""
        parts.append(f"比贏馬{sign}{delta_win}磅")

    return {
        "jockey_clean": jockey_clean,
        "claim": claim,
        "allocated_weight": alloc,
        "actual_weight": actual,
        "last_actual_weight": last_wt,
        "last_win_weight": last_win_wt,
        "delta_vs_last": delta_last,
        "delta_vs_last_win": delta_win,
        "summary": "｜".join(parts),
    }


def parse_record_stats(rec_str: Any) -> dict:
    """萬用戰績解析：兼容 '44(1-3-6-5-29)'、'48 (3-4-5-2-34)'、'3-3-7-53' 及單一整數 '48'。"""
    s = str(rec_str or "").strip()
    empty = {"starts": 0, "win": 0, "p2": 0, "p3": 0, "top3": 0, "win_rate": 0.0, "top3_rate": 0.0, "valid_detail": False}
    if not s or s in ("-", "--", "0", "0(0-0-0-0-0)"):
        return empty

    # 格式 A: Total(1-2-3-4-Unp) 或 Total (1-2-3-4)
    m_paren = re.search(r"(\d+)\s*\(\s*(\d+)-(\d+)-(\d+)(?:-(\d+))?(?:-(\d+))?\s*\)", s)
    if m_paren:
        starts = int(m_paren.group(1))
        w, p2, p3 = int(m_paren.group(2)), int(m_paren.group(3)), int(m_paren.group(4))
        top3 = w + p2 + p3
        starts = max(starts, top3)
        return {
            "starts": starts,
            "win": w,
            "p2": p2,
            "p3": p3,
            "top3": top3,
            "win_rate": round(w / starts, 3) if starts else 0.0,
            "top3_rate": round(top3 / starts, 3) if starts else 0.0,
            "valid_detail": True,
        }

    # 格式 B: 冠-亞-季-總出賽次數 (HTML 4段式，例如 3-3-7-53)
    m_four = re.match(r"^(\d+)-(\d+)-(\d+)-(\d+)$", s)
    if m_four:
        w, p2, p3, total = (int(m_four.group(i)) for i in range(1, 5))
        top3 = w + p2 + p3
        if total >= top3:
            return {
                "starts": total,
                "win": w,
                "p2": p2,
                "p3": p3,
                "top3": top3,
                "win_rate": round(w / total, 3) if total else 0.0,
                "top3_rate": round(top3 / total, 3) if total else 0.0,
                "valid_detail": True,
            }

    # 格式 C: 舊資料單一總出賽整數 (例如 "48")
    if s.isdigit():
        return {**empty, "starts": int(s), "valid_detail": False}

    return empty


def parse_odds_cell_map(cell_str: Any) -> dict[str, float]:
    """解析 '1:3.5 | 2:12.0' 或 '1-6:6.3 | 2-6:4.9' 為 dict。"""
    res: dict[str, float] = {}
    for chunk in str(cell_str or "").split("|"):
        part = chunk.strip()
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        fv = safe_float(v)
        if fv is not None and fv > 0:
            key = k.strip()
            if "-" in key:
                nums = [str(int(x)) for x in re.findall(r"\d+", key)]
                if len(nums) == 2:
                    nums.sort(key=int)
                    key = f"{nums[0]}-{nums[1]}"
            elif key.isdigit():
                key = str(int(key))
            res[key] = fv
    return res


def get_pair_odds(matrix: dict[str, float], h1: Any, h2: Any) -> float | None:
    n1, n2 = safe_int(h1), safe_int(h2)
    if not n1 or not n2 or n1 == n2:
        return None
    a, b = sorted((n1, n2))
    return matrix.get(f"{a}-{b}")


def compute_empirical_standards(std_rows: list[dict], all_runs: list[dict]) -> dict[tuple[str, int, str], dict]:
    """整合《跑道標準與紀錄時間》與《歷季賽績庫》好地頭馬/三甲中位數，確保標準完賽秒數與標準末400秒數絕不空白。"""
    lookup: dict[tuple[str, int, str], dict] = {}

    def track_key(trk_txt: str) -> str:
        if is_awt_track(trk_txt):
            return "ST_AWT"
        if is_hv_track(trk_txt):
            return "HV_TURF"
        return "ST_TURF"

    for row in std_rows:
        tk = track_key(row.get("馬場跑道", ""))
        dist = safe_int(row.get("途程"), 0)
        cls = str(row.get("班次", "")).strip()
        if not dist or not cls:
            continue
        std_sec = safe_float(row.get("標準完賽秒數"))
        s400 = safe_float(row.get("標準末400秒數"))
        lookup[(tk, dist, cls)] = {
            "std_sec": std_sec if (std_sec and std_sec > 40) else None,
            "std_400": s400 if (s400 and 20.0 <= s400 <= 27.5) else None,
        }

    # 由歷季好地/好至快地前3名賽績計算實戰中位數補空
    sec_buckets: dict[tuple[str, int, str], list[float]] = {}
    l400_buckets: dict[tuple[str, int, str], list[float]] = {}
    for r in all_runs:
        plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))))
        if not plc or plc > 3:
            continue
        going = str(r.get("掛牌", ""))
        if going and not any(g in going for g in ("好地", "好至快", "正常")):
            continue
        tk = track_key(r.get("馬場跑道", ""))
        dist = safe_int(r.get("途程"), 0)
        cls = str(r.get("班次", "")).strip()
        if not dist or not cls:
            continue
        fsec = safe_float(r.get("完賽秒數"))
        if fsec and 50.0 <= fsec <= 165.0:
            sec_buckets.setdefault((tk, dist, cls), []).append(fsec)
        l400 = safe_float(r.get("末400秒數"))
        if l400 and 20.5 <= l400 <= 26.8:
            l400_buckets.setdefault((tk, dist, cls), []).append(l400)

    all_keys = set(lookup.keys()) | set(sec_buckets.keys()) | set(l400_buckets.keys())
    for k in all_keys:
        entry = lookup.setdefault(k, {"std_sec": None, "std_400": None})
        if entry["std_sec"] is None and len(sec_buckets.get(k, [])) >= 3:
            entry["std_sec"] = round(median(sec_buckets[k]), 2)
        if entry["std_400"] is None and len(l400_buckets.get(k, [])) >= 3:
            entry["std_400"] = round(median(l400_buckets[k]), 2)

    return lookup


def resolve_race_standard(
    std_lookup: dict[tuple[str, int, str], dict], venue_type: str, dist: int, r_class: str
) -> tuple[float, float]:
    """回傳 (標準完賽秒數, 標準末400秒數)。"""
    cls_norm = r_class.strip()
    if any(g in cls_norm for g in ("一級賽", "二級賽", "三級賽", "G1", "G2", "G3")):
        cls_key = "分級賽"
    else:
        cls_key = cls_norm

    hit = std_lookup.get((venue_type, dist, cls_key)) or std_lookup.get((venue_type, dist, cls_norm))

    default_400_map = {
        1000: 22.50,
        1200: 22.75,
        1400: 22.90,
        1600: 23.15,
        1650: 23.30,
        1800: 23.45,
        2000: 23.65,
        2200: 23.80,
        2400: 23.95,
    }
    default_sec_map = {
        1000: 56.80,
        1200: 69.30,
        1400: 81.90,
        1600: 94.50,
        1650: 99.60,
        1800: 107.60,
        2000: 121.20,
        2200: 135.50,
        2400: 147.50,
    }
    base_400 = default_400_map.get(dist, 23.05)
    base_sec = default_sec_map.get(dist, max(56.0, dist * 0.0585))
    if venue_type == "ST_AWT":
        base_400 += 0.35
        base_sec += 0.45
    elif venue_type == "HV_TURF" and dist == 1200:
        base_sec += 0.45

    cr = CLASS_RANK_MAP.get(cls_norm, 3.5)
    cls_offset = (cr - 3.5) * 0.16
    fallback_400 = round(base_400 + cls_offset, 2)
    fallback_sec = round(base_sec + cls_offset * 2.2, 2)

    std_sec = hit["std_sec"] if (hit and hit.get("std_sec")) else fallback_sec
    std_400 = hit["std_400"] if (hit and hit.get("std_400")) else fallback_400
    return (std_sec, std_400)


def analyze_gear_transition(today_gear: str, h_runs: list[dict], h_trials: list[dict]) -> dict:
    """比對今仗配備、上仗往績配備與試閘配備，識別主動催化訊號。"""
    g = str(today_gear or "").strip()
    if g in ("-", "--"):
        g = ""
    last_gear = str(h_runs[0].get("配備", "")).strip() if h_runs else ""
    trial_gears = " ".join(str(t.get("配備", "")) for t in h_trials[:2])

    speed_add = bool(re.search(r"\b(B1|B2|BO1|CP1|PC1|SR1|V1)\b", g))
    relax_remove = bool(re.search(r"(B-|CP-|BO-|PC-)", g)) or (
        ("B" in last_gear and "B" not in g and "B-" in g)
    )
    tongue_tie_add = "TT1" in g or ("TT" in g and "TT" not in last_gear and bool(h_runs))
    tested_in_trial = False
    for code in ("B", "CP", "TT", "V", "PC"):
        if f"{code}1" in g and code in trial_gears:
            tested_in_trial = True

    notes = []
    if speed_add:
        notes.append(f"配備提速催化({g}" + ("·試閘已試準)" if tested_in_trial else ")"))
    if relax_remove:
        notes.append(f"除罩放鬆留力({g})")
    if tongue_tie_add:
        notes.append("初綁舌帶改善呼吸(TT1)")

    return {
        "raw": g or "-",
        "speed_catalyst": speed_add,
        "relax_catalyst": relax_remove,
        "tt_catalyst": tongue_tie_add,
        "tested_in_trial": tested_in_trial,
        "note": "、".join(notes),
    }


def classify_running_style_and_incidents(h_runs: list[dict], gear_info: dict, dist: int) -> dict:
    """由近 5 仗 S:沿途走位 與 AC:競賽事件/備註 客觀量化跑法、慢閘率與受阻平反。"""
    early_positions = []
    turn_positions = []
    slow_gate_cnt = 0
    excused_recent = False
    excuse_note = ""

    recent = h_runs[:5]
    for idx, r in enumerate(recent):
        pos_tokens = [int(x) for x in re.findall(r"\b(\d{1,2})\b", str(r.get("沿途走位", "")))]
        if pos_tokens:
            r_dist = safe_int(r.get("途程"), dist) or dist
            weight = 1.3 if abs(r_dist - dist) <= 250 else 0.8
            early_p = pos_tokens[0] if len(pos_tokens) == 1 else (pos_tokens[0] * 0.6 + pos_tokens[1] * 0.4)
            turn_p = pos_tokens[-2] if len(pos_tokens) >= 2 else pos_tokens[0]
            early_positions.append((early_p, weight))
            turn_positions.append((turn_p, weight))

        inc = str(r.get("競賽事件/備註", ""))
        if any(k in inc for k in ("慢閘", "出閘緩慢", "出閘笨拙", "躍出時失地", "失地甚多")):
            slow_gate_cnt += 1
        if idx <= 1 and any(
            k in inc for k in ("受困", "未能望空", "勒避", "收慢避開", "走外疊", "沒有遮擋", "受阻")
        ):
            plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))), 99)
            if plc and 2 <= plc <= 8:
                excused_recent = True
                if not excuse_note:
                    excuse_note = f"近仗受阻可平反(*{r.get('場次', '')}場:{inc[:28]})"

    if early_positions:
        w_sum = sum(w for _, w in early_positions)
        avg_early = sum(p * w for p, w in early_positions) / w_sum
        avg_turn = sum(p * w for p, w in turn_positions) / w_sum
    else:
        avg_early = 6.5
        avg_turn = 6.5

    if gear_info["speed_catalyst"]:
        avg_early = max(1.3, avg_early - 1.5)
        avg_turn = max(1.5, avg_turn - 1.2)
    elif gear_info["relax_catalyst"]:
        avg_early = min(11.0, avg_early + 1.2)

    if avg_early <= 2.4:
        style = "領放"
    elif avg_early <= 4.8:
        style = "跟前"
    elif avg_early <= 8.2:
        style = "居中"
    else:
        style = "後追"

    return {
        "style": style,
        "avg_early_pos": round(avg_early, 2),
        "avg_turn_pos": round(avg_turn, 2),
        "slow_gate_freq": round(slow_gate_cnt / len(recent), 2) if recent else 0.0,
        "excused_recent": excused_recent,
        "excuse_note": excuse_note,
        "is_unraced": len(h_runs) == 0,
    }


def parse_inday_bias_state(postmortem_rows: list[dict], target_date: str, race_no: int) -> dict:
    """讀取同賽日最新且涵蓋目標場次的《賽後覆盤與跑道狀態》結論（⚪/🟡/🔴）。"""
    default_state = {
        "active": False,
        "confidence": "⚪",
        "source_race": "",
        "golden_lane": "",
        "pace_bias": "",
        "override_note": "",
        "favor_outer": False,
        "favor_inside": False,
        "favor_front": False,
        "favor_closer": False,
    }
    day_rows = [r for r in postmortem_rows if norm_date(r.get("賽日")) == target_date]
    if not day_rows:
        return default_state

    # 取最新一場覆盤紀錄
    def extract_max_r(r: dict) -> int:
        nums = [int(x) for x in re.findall(r"\d+", str(r.get("場次", "")))]
        return max(nums) if nums else 0

    day_rows.sort(key=extract_max_r, reverse=True)
    latest = day_rows[0]
    max_done_r = extract_max_r(latest)
    if max_done_r >= race_no and max_done_r > 0:
        # 尋找早於目標場次的覆盤（防回測時偷看未來）
        earlier = [r for r in day_rows if 0 < extract_max_r(r) < race_no]
        if not earlier:
            return default_state
        latest = earlier[0]

    ov = str(latest.get("劇本3覆蓋", ""))
    gl = str(latest.get("實測黃金跑線", ""))
    pb = str(latest.get("實測步速傾向", ""))
    combined = f"{gl} {pb} {ov}"

    conf = "🔴" if "🔴" in ov else ("🟡" if "🟡" in ov else "⚪")
    favor_outer = any(k in combined for k in ("外疊", "中疊", "中外疊", "外檔", "2-4疊", "3-5疊"))
    favor_inside = (not favor_outer) and any(k in combined for k in ("貼欄", "內欄", "1-2疊", "內檔"))
    favor_front = any(k in combined for k in ("前領", "一放到底", "利放頭", "利跟前"))
    favor_closer = (not favor_front) and any(k in combined for k in ("利後上", "後追", "中後追"))

    return {
        "active": conf in ("🟡", "🔴"),
        "confidence": conf,
        "source_race": str(latest.get("場次", "")),
        "golden_lane": gl,
        "pace_bias": pb,
        "override_note": ov,
        "favor_outer": favor_outer,
        "favor_inside": favor_inside,
        "favor_front": favor_front,
        "favor_closer": favor_closer,
    }


def parse_wind_environment(weather_row: dict, venue_type: str) -> dict:
    """安全解析真實風速與逆風/順風判定（過濾靜態圖例 41/62 km/h 假數值）。"""
    wind_raw = str((weather_row or {}).get("直路風向風速", "--") or "--")
    notes = str((weather_row or {}).get("跑道及天氣備註", "") or "")

    m_spd = re.search(r"風速\s*(\d+(?:\.\d+)?)\s*km/h", wind_raw, flags=re.I)
    m_gst = re.search(r"陣風\s*(\d+(?:\.\d+)?)\s*km/h", wind_raw, flags=re.I)
    spd = float(m_spd.group(1)) if m_spd else 0.0
    gst = float(m_gst.group(1)) if m_gst else 0.0

    # 防呆：若舊表仍殘留圖例假數字 41 / 62 km/h 且無颱風備註，降級為未核實微風，防止污染物理模型
    if spd == 41.0 and gst == 62.0 and "颱風" not in notes and "三號" not in notes:
        spd, gst = 0.0, 0.0
        wind_raw = f"{wind_raw.split()[0]} (舊圖例41/62假值已自動過濾)"

    # 沙田主直路朝東北，東北/偏東屬迎頭逆風；跑馬地主直路朝北偏西北，北/西北屬迎頭逆風
    if venue_type in ("ST_TURF", "ST_AWT"):
        is_headwind = any(d in wind_raw for d in ("東北", "偏東", "東風"))
        is_tailwind = any(d in wind_raw for d in ("西南", "偏西", "西風"))
    else:
        is_headwind = any(d in wind_raw for d in ("西北", "北風", "偏北"))
        is_tailwind = any(d in wind_raw for d in ("東南", "南風", "偏南"))

    strong = spd >= 25.0 or gst >= 40.0
    return {
        "wind_str": wind_raw,
        "speed_kmh": spd,
        "gust_kmh": gst,
        "is_strong": strong,
        "is_headwind": is_headwind,
        "is_tailwind": is_tailwind,
    }


def analyze_race_quant(
    race_no: int,
    r_cards: list[dict],
    horse_map: dict[str, dict],
    runs_by_hid: dict[str, list[dict]],
    trials_by_hid: dict[str, list[dict]],
    std_lookup: dict[tuple[str, int, str], dict],
    weather_row: dict,
    odds_row: dict,
    postmortem_rows: list[dict],
    target_date: str,
) -> dict:
    """對單一場次執行完整 v6.4 量化物理運算、勝率推導、實賠檢核與單邊檔位自檢。"""
    if not r_cards:
        raise ValueError(f"第 {race_no} 場無出賽排位資料")

    dist = safe_int(r_cards[0].get("途程"), 1200) or 1200
    r_class = str(r_cards[0].get("班次", "")).strip()
    course_label = str(r_cards[0].get("馬場欄位", "ST")).strip()
    weather_note = str((weather_row or {}).get("跑道及天氣備註", ""))

    geom = parse_rail_geometry(course_label, weather_note, dist)
    venue_type = geom["venue_type"]
    is_st_1000 = venue_type == "ST_TURF" and dist == 1000

    going = (
        str((weather_row or {}).get("泥地掛牌", "好地"))
        if venue_type == "ST_AWT"
        else str((weather_row or {}).get("草地掛牌", "好地"))
    )
    if going in ("", "--"):
        going = "好地"

    std_sec, std_400 = resolve_race_standard(std_lookup, venue_type, dist, r_class)
    bias_state = parse_inday_bias_state(postmortem_rows, target_date, race_no)
    wind_env = parse_wind_environment(weather_row, venue_type)

    win_map = parse_odds_cell_map((odds_row or {}).get("獨贏賠率(WIN)", ""))
    pla_map = parse_odds_cell_map((odds_row or {}).get("位置賠率(PLA)", ""))
    qin_matrix = parse_odds_cell_map((odds_row or {}).get("連贏完整矩陣(QIN_ALL)", ""))
    qpl_matrix = parse_odds_cell_map((odds_row or {}).get("位置Q完整矩陣(QPL_ALL)", ""))
    steam_raw = str((odds_row or {}).get("熱門變動與落飛提示", "") or "")

    # 解析落飛馬號集合
    steamer_hnos: set[str] = set()
    drifter_hnos: set[str] = set()
    for m_st in re.finditer(r"落飛[^|]*?(\d{1,2})號", steam_raw):
        steamer_hnos.add(str(int(m_st.group(1))))
    for m_dr in re.finditer(r"回飛[^|]*?(\d{1,2})號", steam_raw):
        drifter_hnos.add(str(int(m_dr.group(1))))

    # 第一輪：逐駒收集基本面、跑法與減磅數據
    pre_runners = []
    debutant_cnt = 0
    for rc in sorted(r_cards, key=lambda x: safe_int(x.get("馬號"), 99)):
        hno = str(safe_int(rc.get("馬號"), 0))
        hid = str(rc.get("horse_id", "")).strip()
        hprof = horse_map.get(hid, {})
        h_runs = runs_by_hid.get(hid, [])
        h_trials = trials_by_hid.get(hid, [])

        wt_info = compute_weight_metrics(rc.get("負磅"), rc.get("騎師", ""), h_runs)
        gear_info = analyze_gear_transition(rc.get("配備", ""), h_runs, h_trials)
        style_info = classify_running_style_and_incidents(h_runs, gear_info, dist)
        if style_info["is_unraced"]:
            debutant_cnt += 1

        raw_draw = safe_int(rc.get("原排檔"), 7) or 7
        actual_draw = safe_int(rc.get("實質檔位"), raw_draw) or raw_draw

        pre_runners.append({
            "hno": hno,
            "hid": hid,
            "card": rc,
            "prof": hprof,
            "runs": h_runs,
            "trials": h_trials,
            "wt": wt_info,
            "gear": gear_info,
            "style": style_info,
            "raw_draw": raw_draw,
            "draw": actual_draw,
            "draw_inward_shift": max(0, raw_draw - actual_draw),
            "win_odds": win_map.get(hno),
            "pla_odds": pla_map.get(hno),
            "is_steamer": hno in steamer_hnos,
            "is_drifter": hno in drifter_hnos,
        })

    # 第二輪：全場步速格局推演
    leaders = [r for r in pre_runners if r["style"]["style"] == "領放"]
    on_pacers = [r for r in pre_runners if r["style"]["style"] == "跟前"]
    if len(leaders) == 0 and len(on_pacers) <= 2:
        pace_regime = "SLOW"
        pace_tag = "慢步速控制局(利單騎領放/前中列)"
    elif len(leaders) >= 3 or (len(leaders) == 2 and len(on_pacers) >= 4):
        pace_regime = "FAST"
        pace_tag = f"偏快步速消耗局({len(leaders)}駒搶放·利遮擋後追)"
    else:
        pace_regime = "NORMAL"
        pace_tag = "正常均衡步速(視遮擋與跑線發揮)"

    inside_has_speed = any(
        r["draw"] <= 5 and r["style"]["style"] in ("領放", "跟前") for r in pre_runners
    )

    # 第三輪：全場起步前速分布圖（Early-Speed Map：檔位 × 鄰馬起步步速 × 自身前速歷史）
    # 檔位只作加權因子而非寫死必選/必殺，必須先比對內/外側快馬數量決定每駒實際走位與疊數
    early_speed_map = {
        r["hno"]: r["style"]["avg_early_pos"] + r["style"]["slow_gate_freq"] * 1.5
        for r in pre_runners
    }
    pace_order = sorted(
        pre_runners,
        key=lambda r: (
            r["style"]["avg_turn_pos"] + r["style"]["slow_gate_freq"] * 1.5,
            -r["draw"] if is_st_1000 else r["draw"],
        ),
    )
    order_rank_map = {r["hno"]: idx for idx, r in enumerate(pace_order)}
    today_cls_rank = CLASS_RANK_MAP.get(r_class, 3.5)

    quant_runners = []
    for r in pre_runners:
        hno = r["hno"]
        d = r["draw"]
        st_name = r["style"]["style"]
        my_es = early_speed_map[hno]
        p_idx = order_rank_map[hno]
        # 計算同場內側／外側較快或同級前速馬匹數量（動態決定能否順暢切入或會否陷入包廂／外疊）
        inner_faster_cnt = sum(
            1
            for x in pre_runners
            if x["hno"] != hno
            and x["draw"] < d
            and x["style"]["style"] in ("領放", "跟前")
            and early_speed_map[x["hno"]] <= my_es + 0.6
        )
        outer_faster_cnt = sum(
            1
            for x in pre_runners
            if x["hno"] != hno
            and x["draw"] > d
            and x["style"]["style"] in ("領放", "跟前")
            and early_speed_map[x["hno"]] < my_es - 0.5
        )
        # 模擬器視覺 400m 馬位距離（保持真實車群展開度 0 ~ 8.5 馬位），但物理耗時需扣除弱馬領放末段潰敗效應
        spread = 0.68 if pace_regime == "FAST" else (0.52 if pace_regime == "SLOW" else 0.60)
        pos_400m = round(p_idx * spread, 2)

        # 預期疊數與遮擋（以「檔位 × 內外側鄰馬起步步速 × 自身前速歷史」動態推演）
        has_cover = True
        traffic_delay = 0.0
        if is_st_1000:
            if d >= 10:
                lane_400, lane_fin = 6.5, 6.8
                has_cover = p_idx > 1
                tactic = f"{d}檔貼看台外欄順走"
            elif d >= 6:
                lane_400, lane_fin = 4.6, 5.8
                tactic = f"{d}檔中向外欄推進"
            else:
                lane_400, lane_fin = 2.0, 3.8
                lane_pen = 0.04 if geom["rail_code"] in ("C", "C+3") else 0.12
                traffic_delay += lane_pen
                tactic = f"{d}檔內側靠外移近主群"
        elif venue_type == "ST_AWT":
            if p_idx == 0 or (st_name == "領放" and inner_faster_cnt == 0):
                lane_400, lane_fin = 1.1, 1.3
                has_cover = False
                tactic = f"{d}檔內側無快馬搶放免食泥"
            elif d >= 6 and st_name in ("領放", "跟前", "居中"):
                lane_400, lane_fin = (2.9, 3.6) if inner_faster_cnt >= 2 else (2.2, 3.1)
                has_cover = p_idx >= 3 or inner_faster_cnt >= 1
                tactic = f"{d}檔外疊望空免食泥"
            else:
                lane_400, lane_fin = 1.4, 2.5
                traffic_delay += 0.11 if (p_idx >= 3 and outer_faster_cnt >= 2) else (0.07 if p_idx >= 3 else 0.03)
                tactic = f"{d}檔內側受泥頭與外側快馬考驗"
        else:
            # 沙田草地 & 跑馬地草地（依內外側鄰馬前速動態決定實際佔位，絕不寫死檔號）
            if p_idx == 0 or (st_name == "領放" and inner_faster_cnt == 0):
                lane_400, lane_fin = 1.0, 1.2
                has_cover = False
                tactic = f"{d}檔內側無快馬順切領放" if d > 5 else f"{d}檔順放守好位"
            elif st_name in ("領放", "跟前"):
                if inner_faster_cnt == 0:
                    lane_400, lane_fin = 1.4, 2.1
                    tactic = f"{d}檔順暢切入貼欄前列"
                elif inner_faster_cnt == 1 or dist in (1400, 1600) or (venue_type == "HV_TURF" and dist == 1800):
                    lane_400, lane_fin = 1.9, 2.6
                    tactic = f"{d}檔跟隨內側快馬切入二疊遮擋"
                else:
                    # 只有外檔跟前且內側有 >=2 匹更快馬匹頂住時，才被迫走三疊無遮擋
                    lane_400, lane_fin = 3.1, 3.7
                    has_cover = False
                    tactic = f"{d}檔內側{inner_faster_cnt}快馬頂住恐走外疊"
            else:
                # 居中 / 後追馬：內檔遇外側多快馬切入反易陷包廂；外檔順勢留後切入二疊移出衝刺
                if d <= 3:
                    lane_400, lane_fin = 1.2, 2.8
                    if outer_faster_cnt >= 2 or r["style"]["slow_gate_freq"] >= 0.3:
                        traffic_delay += 0.13
                        tactic = f"{d}檔外側多快馬切入防內欄包廂受困"
                    else:
                        traffic_delay += 0.05
                        tactic = f"{d}檔內欄省位易移出望空"
                elif d <= 8:
                    lane_400, lane_fin = 2.0, 3.4
                    traffic_delay += 0.03
                    tactic = f"{d}檔二疊有遮擋移出衝刺"
                else:
                    lane_400, lane_fin = 2.2, 3.8
                    tactic = f"{d}檔順勢切入二疊避擠移出強衝"

        # 步速標準化 Base_Last400 提取
        norm_400_samples = []
        best_time_ref = "未有同程完賽紀錄"
        for run in r["runs"][:6]:
            l400 = safe_float(run.get("末400秒數"))
            fsec = safe_float(run.get("完賽秒數"))
            r_dist = safe_int(run.get("途程"), 0)
            r_trk_type = (
                "ST_AWT"
                if is_awt_track(run.get("馬場跑道", ""))
                else ("HV_TURF" if is_hv_track(run.get("馬場跑道", "")) else "ST_TURF")
            )
            r_cls = str(run.get("班次", r_class)).strip()
            if r_dist == dist and r_trk_type == venue_type and run.get("完成時間") and best_time_ref.startswith("未有"):
                best_time_ref = f"{run.get('完成時間')} ({run.get('掛牌', '好')}/*{run.get('場次', '')}場)"

            if l400 and 20.5 <= l400 <= 26.8:
                run_std_sec, run_std_400 = resolve_race_standard(std_lookup, r_trk_type, r_dist or dist, r_cls)
                # 將不同途程末400折算回今仗標準末400基準，並修正慢步速假快偏差
                scaled_400 = std_400 + (l400 - run_std_400)
                if fsec and run_std_sec and "好" in str(run.get("掛牌", "")):
                    slow_excess = fsec - run_std_sec
                    if slow_excess > 0.65:
                        scaled_400 += min(0.35, (slow_excess - 0.65) * 0.22)
                rank_400 = safe_int(run.get("同場末400排名"), 6) or 6
                if rank_400 <= 2:
                    scaled_400 -= 0.06
                norm_400_samples.append(scaled_400)

        if norm_400_samples:
            norm_400_samples.sort()
            base_last400 = (
                norm_400_samples[0] * 0.55 + norm_400_samples[1] * 0.45
                if len(norm_400_samples) >= 2
                else norm_400_samples[0]
            )
        else:
            # 初出馬或無分段往績：依試閘表現與進口類別估計
            trial_bonus = -0.12 if (len(r["trials"]) >= 2 and r["card"].get("騎師親試") == "是") else 0.06
            imp_bonus = -0.06 if r["prof"].get("進口類別(PP/PPG)") == "PP" else 0.04
            base_last400 = std_400 + 0.12 + trial_bonus + imp_bonus

        # 物理與基本面修正項（防重複扣分）
        adj = 0.0
        highlights = []
        risks = []

        # 1) 餘勢加速差 (Z欄)
        if r["runs"]:
            z_delta = safe_float(r["runs"][0].get("餘勢加速差"))
            if z_delta is not None:
                if z_delta <= 0.22:
                    adj -= 0.07
                    highlights.append(f"上仗末段餘勢強({z_delta:+.2f}s)")
                elif z_delta >= 0.85:
                    adj += 0.12

        # 2) 負磅物理折算 + 見習減磅動態 +-磅
        actual_wt = r["wt"]["actual_weight"]
        adj += (actual_wt - 125.0) * 0.020
        if r["wt"]["delta_vs_last"] is not None and r["wt"]["delta_vs_last"] <= -5:
            adj -= 0.06
            highlights.append(f"驟減{abs(r['wt']['delta_vs_last'])}磅({r['wt']['summary']})")
        elif actual_wt >= 133 and (pace_regime == "FAST" or (wind_env["is_strong"] and wind_env["is_headwind"])):
            adj += 0.07
            risks.append(f"頂磅{actual_wt}磅遇消耗局")

        # 3) 真實風阻折算
        if wind_env["is_strong"] and wind_env["is_headwind"]:
            if not has_cover:
                adj += 0.18
                risks.append("直路強逆風無遮擋頂風")
            else:
                adj += 0.03

        # 4) 年齡成長 × 操練負荷（含從化低快操豁免）
        age_m = re.search(r"(\d+)\s*歲?", str(r["prof"].get("出生地/馬齡", "")))
        age = int(age_m.group(1)) if age_m else 4
        fast_work = safe_int(r["card"].get("晨操14日快操"), 0) or 0
        j_trial = str(r["card"].get("騎師親試", "")) == "是"
        has_conghua = any("從化" in str(t.get("場地與跑道", "")) for t in r["trials"][:2])

        if age <= 4 and fast_work >= 4 and j_trial:
            adj -= 0.09
            highlights.append(f"{age}歲當起操足親試")
        elif 5 <= age <= 6 and fast_work == 0 and not has_conghua and not r["trials"]:
            adj += 0.10
            risks.append("近14日零快操且無從化試閘")
        elif age >= 7:
            top_sec_recent = any((safe_int(x.get("同場末400排名"), 9) or 9) <= 3 for x in r["runs"][:3])
            if not (top_sec_recent and j_trial):
                adj += 0.10

        # 5) 升降班、評分反彈區、路程/場地/騎練專長與傷患平反
        if r["runs"]:
            last_cls_rank = CLASS_RANK_MAP.get(str(r["runs"][0].get("班次", "")).strip(), today_cls_rank)
            if today_cls_rank - last_cls_rank >= 0.8:
                adj -= 0.11
                highlights.append(f"降班作戰({r['runs'][0].get('班次')}→{r_class})")
            elif last_cls_rank - today_cls_rank >= 0.8:
                adj += 0.07
                risks.append(f"升班挑戰({r['runs'][0].get('班次')}→{r_class})")

        cur_rtg = safe_int(r["prof"].get("現時評分"))
        init_rtg = safe_int(r["prof"].get("季初評分"))
        if cur_rtg and init_rtg and (init_rtg - cur_rtg) >= 7:
            adj -= 0.06
            highlights.append(f"評分較季初減{init_rtg - cur_rtg}分入反彈區")

        cd_stats = parse_record_stats(r["card"].get("同場同程戰績"))
        dist_stats = parse_record_stats(r["card"].get("同程戰績"))
        if cd_stats["starts"] >= 3 and cd_stats["top3_rate"] >= 0.45:
            adj -= 0.07
            highlights.append(f"同場同程準繩({r['card'].get('同場同程戰績')})")
        elif dist_stats["starts"] >= 4 and dist_stats["top3"] == 0:
            adj += 0.05

        going_col = (
            "泥地戰績"
            if venue_type == "ST_AWT"
            else ("快地戰績" if "快" in going else ("黏地戰績" if "黏" in going else "好地戰績"))
        )
        g_stats = parse_record_stats(r["prof"].get(going_col))
        if g_stats["starts"] >= 3 and g_stats["top3_rate"] >= 0.50:
            adj -= 0.05

        if r["gear"]["note"]:
            adj -= 0.07 if (r["gear"]["speed_catalyst"] or r["gear"]["relax_catalyst"]) else 0.03
            highlights.append(r["gear"]["note"])

        if r["style"]["excused_recent"]:
            adj -= 0.09
            highlights.append(r["style"]["excuse_note"])

        vet_txt = str(r["card"].get("獸醫摘要", "")).strip()
        if vet_txt and any(k in vet_txt for k in ("流鼻血", "心律不正常", "不良於行", "喘鳴")):
            adj += 0.09
            risks.append(f"獸醫紀錄留意({vet_txt[:22]})")

        if r["is_steamer"]:
            adj -= 0.11
            highlights.append("臨場真錢落飛支持")
        elif r["is_drifter"]:
            adj += 0.06

        # 6) 步速錯配紅利 / 懲罰
        if pace_regime == "FAST":
            if st_name in ("居中", "後追"):
                adj -= 0.10
            elif st_name == "領放":
                adj += 0.11
                risks.append("快步速前領互燒消耗")
        elif pace_regime == "SLOW":
            if p_idx <= 1:
                adj -= 0.12
                highlights.append("慢步速單騎順放賺形勢")
            elif st_name == "後追":
                adj += 0.11
                risks.append("慢步速後追蝕形勢")

        # 7) 橫向疊數時間稅 (Lane_Tax) 與場中滾動覆盤修正 (InDay_Bias)
        if is_st_1000:
            lane_tax = 0.0 if d >= 8 else 0.05
        else:
            avg_lane = (lane_400 + lane_fin) * 0.5
            lane_tax = max(0.0, (avg_lane - 1.2) * 0.065)
            if geom["worked_back"] and avg_lane >= 2.0 and has_cover:
                lane_tax *= 0.65  # 谷草向後移欄長直路減輕有遮擋中外疊稅

        if bias_state["active"]:
            # 場中偏移只作「平滑加權」且依直路預期實際衝刺疊數 (lane_fin) 判讀，絕非按檔號寫死必選
            w_mult = 0.11 if bias_state["confidence"] == "🔴" else 0.06
            if bias_state["favor_outer"] and lane_fin >= 2.8:
                adj -= w_mult
                lane_tax *= 0.45
                highlights.append(f"預期直路移出{round(lane_fin, 1)}疊契合{bias_state['confidence']}跑線")
            elif bias_state["favor_inside"] and lane_fin <= 2.2:
                adj -= w_mult * 0.8
            if bias_state["favor_front"] and st_name in ("領放", "跟前"):
                adj -= w_mult * 0.7
            elif bias_state["favor_closer"] and st_name in ("居中", "後追"):
                adj -= w_mult * 0.7

        # 修正：歷史末400秒數已反映馬匹自身跑法（後追馬本身末段比領放馬快 0.5~0.9s），
        # 若對無分段紀錄或冷門前領馬直接套用 pos_400m * 0.16s 會造成前領冷馬虛假優勢；改用標準化折算係數 0.055s/馬位
        adj_last400 = round(max(20.6, min(26.4, base_last400 + adj)), 2)
        t_total = round((pos_400m * 0.055) + adj_last400 + lane_tax + traffic_delay, 3)

        quant_runners.append({
            **r,
            "pos_400m": pos_400m,
            "lane_400": round(lane_400, 1),
            "lane_fin": round(lane_fin, 1),
            "has_cover": has_cover,
            "adj_last400": adj_last400,
            "lane_tax": round(lane_tax, 3),
            "traffic_delay": round(traffic_delay, 3),
            "t_total": t_total,
            "tactic": tactic,
            "best_time_ref": best_time_ref,
            "highlights": highlights[:4],
            "risks": risks[:3],
        })

    # 第四輪：T_total -> Softmax 物理勝率，並與去水市場實力先驗平衡校準（兼顧命中率與值搏率，杜絕盲目選 50-99 倍空氣大冷）
    min_t = min(x["t_total"] for x in quant_runners)
    temperature = 0.28
    phys_raw = [math.exp(-(x["t_total"] - min_t) / temperature) for x in quant_runners]
    phys_sum = sum(phys_raw) or 1.0
    phys_probs = [v / phys_sum for v in phys_raw]

    has_market = sum(1 for x in quant_runners if x["win_odds"]) >= max(3, len(quant_runners) // 2)
    if has_market:
        mkt_raw = [1.0 / max(1.20, x["win_odds"] or 45.0) for x in quant_runners]
        mkt_sum = sum(mkt_raw) or 1.0
        mkt_probs = [v / mkt_sum for v in mkt_raw]
        blended = []
        for idx_r, (pp, mp) in enumerate(zip(phys_probs, mkt_probs)):
            w_odds = quant_runners[idx_r]["win_odds"] or 35.0
            n_hi = len(quant_runners[idx_r]["highlights"])
            is_stm = quant_runners[idx_r]["is_steamer"]
            # 大冷門 (>30倍) 除非有落飛或 >=2 項硬核平反/降班亮點，否則限制純公式虛高權重，確保核心推介「值搏且較高機會中」
            if w_odds > 32.0 and not is_stm and n_hi < 2:
                b_val = 0.28 * pp + 0.72 * mp
            else:
                b_val = 0.48 * pp + 0.52 * mp
            blended.append(b_val)
    else:
        blended = phys_probs

    b_sum = sum(blended) or 1.0
    raw_pcts = [round((v / b_sum) * 100.0, 1) for v in blended]

    # 按綜合實力分數排序定出唯一名次 (1..N)，並將 T_total 微調對齊確保 Q 欄與 R 欄名次 100% 一致
    ranked_indices = sorted(
        range(len(quant_runners)),
        key=lambda i: (-blended[i], quant_runners[i]["t_total"], int(quant_runners[i]["hno"])),
    )
    # 修正四捨五入差值在第一名身上，確保總和精準 100.0%
    pct_diff = round(100.0 - sum(raw_pcts), 1)
    if ranked_indices:
        raw_pcts[ranked_indices[0]] = round(max(1.0, raw_pcts[ranked_indices[0]] + pct_diff), 1)

    win_t = quant_runners[ranked_indices[0]]["t_total"]
    for rank_pos, idx in enumerate(ranked_indices, start=1):
        qr = quant_runners[idx]
        qr["ai_rank"] = rank_pos
        qr["ai_win_prob"] = raw_pcts[idx]
        if rank_pos == 1:
            qr["margin_lengths"] = 0.0
        else:
            prev_margin = quant_runners[ranked_indices[rank_pos - 2]]["margin_lengths"]
            raw_m = round(max(0.1, (qr["t_total"] - win_t) / 0.16), 1)
            qr["margin_lengths"] = round(max(prev_margin + 0.2, raw_m), 1)

    ranked_runners = [quant_runners[i] for i in ranked_indices]

    # 第五輪：單邊檔位集中強制自檢（v6.3 / v6.4 核心紀律 #4）
    top3 = ranked_runners[:3]
    top3_draws = [x["draw"] for x in top3]
    draw_check_note = ""
    if all(d <= 4 for d in top3_draws):
        opp_candidates = [x for x in ranked_runners[3:] if x["draw"] >= 6]
        if opp_candidates:
            threat = opp_candidates[0]
            # 若相反檔區第一威脅馬勝率極接近第3選（差距 <= 2.2%）且具落飛或級數亮點，自動納入核心第3選破除機械鎖死
            if (top3[2]["ai_win_prob"] - threat["ai_win_prob"]) <= 2.2 and (
                threat["is_steamer"] or len(threat["highlights"]) >= 2
            ):
                top3 = [top3[0], top3[1], threat]
                draw_check_note = (
                    f"【單邊檔位自檢】初選前3偏內檔，經核實外中檔 {threat['hno']}號{threat['card'].get('馬名')}({threat['draw']}檔) "
                    f"具{('、'.join(threat['highlights'][:2]) or '末段威脅')}，已納入核心3駒破除內檔鎖死。"
                )
            else:
                draw_check_note = (
                    f"【單邊檔位自檢】核心3駒排1-4檔；已檢視外中檔最強威脅 {threat['hno']}號{threat['card'].get('馬名')}({threat['draw']}檔，"
                    f"勝率{threat['ai_win_prob']}%)，惟受限於{('、'.join(threat['risks'][:1]) or '綜合耗時略遜')}，維持原選。"
                )
    elif all(d >= 8 for d in top3_draws) and not is_st_1000:
        opp_candidates = [x for x in ranked_runners[3:] if x["draw"] <= 5]
        if opp_candidates:
            threat = opp_candidates[0]
            draw_check_note = (
                f"【單邊檔位自檢】核心3駒偏外檔；已核對內中檔威脅 {threat['hno']}號{threat['card'].get('馬名')}({threat['draw']}檔，"
                f"勝率{threat['ai_win_prob']}%)，評估其實際走位後保留當前配置。"
            )
    else:
        draw_check_note = (
            f"【檔位分布自檢】核心3駒檔位分布為 {'/'.join(str(x['draw']) + '檔' for x in top3)}，涵蓋不同檔區無單邊機械鎖死。"
        )

    # 第六輪：彩池數學實賠檢核與預設三態分流建議
    pool_eval = evaluate_pool_betting(
        top3=top3,
        ranked_runners=ranked_runners,
        qin_matrix=qin_matrix,
        qpl_matrix=qpl_matrix,
        debutant_cnt=debutant_cnt,
        bias_state=bias_state,
    )

    # 預先組裝 18 欄標準 Q 與 R 字串
    q_col_str = " || ".join(
        f"{x['hno']}:{x['ai_rank']}:{x['ai_win_prob']:.1f}%" for x in ranked_runners
    )
    r_col_str = " || ".join(
        f"{x['hno']}:{x['pos_400m']}:{x['lane_400']}:{x['lane_fin']}:{x['adj_last400']}:"
        f"{x['ai_rank']}:{x['margin_lengths']}:{x['tactic']}"
        for x in ranked_runners
    )

    return {
        "race_no": race_no,
        "target_date": target_date,
        "course_label": course_label,
        "distance": dist,
        "race_class": r_class,
        "going": going,
        "std_sec": std_sec,
        "std_400": std_400,
        "geometry": geom,
        "pace_regime": pace_regime,
        "pace_tag": pace_tag,
        "wind_env": wind_env,
        "bias_state": bias_state,
        "debutant_cnt": debutant_cnt,
        "has_market": has_market,
        "steam_raw": steam_raw or "尚未有賠率異動",
        "top3_picks": top3,
        "ranked_runners": ranked_runners,
        "draw_check_note": draw_check_note,
        "pool_eval": pool_eval,
        "q_col_str": q_col_str,
        "r_col_str": r_col_str,
    }


def evaluate_pool_betting(
    top3: list[dict],
    ranked_runners: list[dict],
    qin_matrix: dict[str, float],
    qpl_matrix: dict[str, float],
    debutant_cnt: int,
    bias_state: dict,
) -> dict:
    """根據用戶實戰偏好校準三態投注策略：
    - ACTION（嚴選高勝算＋值搏甜區）：喜好「值搏但較高機會命中」的 3 馬複式互串連贏 Q（共 3 注），
      需有穩健實力馬錨定命中率（Top3 勝率合計達標且含 <=9.5 倍主力），3 注 Q 均價落在 11~58 倍甜區（避開幾百倍空氣冷飛）。
    - MICRO（不建議大舉 3 注出擊之場合）：尋找 1~2 注高值搏小注（1膽拖2腳 2注Q、或半冷單W＋穩健PQ 2注、或精選1~2注PQ/Q）。
    - PASS（完全無優勢或黑盒混戰）：0 注觀望。
    輸出字串嚴格對齊 index.html 視覺注碼卡拆解器（清晰拆出全部 3 注或 1~2 注及每注實賠）。
    """
    if debutant_cnt >= 4:
        return {
            "status": "PASS",
            "status_label": f"🔴 黑盒觀望(同場{debutant_cnt}匹初出新馬)",
            "bet_mode": "完全忍手不下注 (PASS)",
            "bet_combo": "PASS（初出新馬>=4匹觸發黑盒保護）",
            "pool_math": f"初出零往績馬達 {debutant_cnt} 匹，方差過高不下注",
            "pq_switch": "關閉",
        }

    fav_win = min((x["win_odds"] for x in ranked_runners if x["win_odds"]), default=None)
    fav_runner = min(
        (x for x in ranked_runners if x["win_odds"]),
        key=lambda x: x["win_odds"],
        default=None,
    )

    if fav_win is not None and fav_win <= 1.5 and fav_runner and fav_runner["ai_rank"] == 1:
        # 大熱極端壓盤 <=1.5 倍：不硬買 3 注 ACTION，改看能否找 1 注冷腳 PQ/Q 小注，否則 PASS
        cold_leg = next(
            (x for x in ranked_runners[1:4] if (x["win_odds"] or 0) >= 8.0 and len(x["highlights"]) >= 1),
            None,
        )
        if cold_leg:
            qv = get_pair_odds(qin_matrix, fav_runner["hno"], cold_leg["hno"])
            pqv = get_pair_odds(qpl_matrix, fav_runner["hno"], cold_leg["hno"])
            a_no, b_no = sorted((int(fav_runner["hno"]), int(cold_leg["hno"])))
            a_nm = fav_runner["card"].get("馬名") if int(fav_runner["hno"]) == a_no else cold_leg["card"].get("馬名")
            b_nm = cold_leg["card"].get("馬名") if int(cold_leg["hno"]) == b_no else fav_runner["card"].get("馬名")
            if qv and qv >= 8.5:
                legs = [f"連贏Q {a_no}號{a_nm} - {b_no}號{b_nm} (實賠 {qv} 倍)"]
                if pqv and pqv >= 4.5:
                    legs.append(f"位置PQ {a_no}號{a_nm} - {b_no}號{b_nm} (實賠 {pqv} 倍)")
                return {
                    "status": "MICRO",
                    "status_label": f"🟡 強膽拖冷腳輕注({len(legs)}注)",
                    "bet_mode": f"強膽單拖價值冷腳 (小注{len(legs)}注)",
                    "bet_combo": " ＋ ".join(legs),
                    "pool_math": f"大熱 {fav_runner['hno']}號({fav_win}倍)過熱不宜3馬互串，改單拖 {cold_leg['hno']}號 搏高賠邊際",
                    "pq_switch": "開啟" if len(legs) == 2 else "關閉",
                }
        return {
            "status": "PASS",
            "status_label": f"🔴 極端壓盤觀望({fav_runner['hno']}號獨贏{fav_win}倍)",
            "bet_mode": "完全忍手不下注 (PASS)",
            "bet_combo": f"PASS（大熱 {fav_runner['hno']}號{fav_runner['card'].get('馬名')} 壓至 {fav_win} 倍無賠率邊際）",
            "pool_math": "獨贏低於 1.5 倍極端壓盤且無突出冷腳，連贏期望值不足",
            "pq_switch": "關閉",
        }

    if len(top3) < 3:
        return {
            "status": "PASS",
            "status_label": "🔴 出馬不足觀望",
            "bet_mode": "完全忍手不下注 (PASS)",
            "bet_combo": "PASS",
            "pool_math": "有效出賽馬不足",
            "pq_switch": "關閉",
        }

    h1, h2, h3 = top3[0], top3[1], top3[2]

    def fmt_horse(x: dict) -> str:
        return f"{x['hno']}號{x['card'].get('馬名', '')}"

    pairs_meta = []
    for a, b in ((h1, h2), (h1, h3), (h2, h3)):
        na, nb = int(a["hno"]), int(b["hno"])
        lo, hi = (a, b) if na < nb else (b, a)
        key = f"{int(lo['hno'])}-{int(hi['hno'])}"
        qv = get_pair_odds(qin_matrix, na, nb)
        pqv = get_pair_odds(qpl_matrix, na, nb)
        pairs_meta.append({"key": key, "lo": lo, "hi": hi, "q": qv, "pq": pqv})

    q_vals = [(p["key"], p["q"]) for p in pairs_meta if p["q"]]
    pq_vals = [(p["key"], p["pq"]) for p in pairs_meta if p["pq"]]

    # 賽前盲測（尚無 QIN_ALL 賠率矩陣）
    if not q_vals:
        combo_txt = f"複式互串預選：{fmt_horse(h1)} 、 {fmt_horse(h2)} 、 {fmt_horse(h3)}"
        return {
            "status": "MICRO",
            "status_label": "🟡 賽前盲測預判(待開盤檢核實賠)",
            "bet_mode": "3馬複式互串預選 (待臨場實賠確認)",
            "bet_combo": combo_txt,
            "pool_math": "彩池尚未有連贏矩陣，待賠率同步後自動檢核實賠甜區",
            "pq_switch": "待開盤",
        }

    avg_q = round(sum(v for _, v in q_vals) / len(q_vals), 1)
    min_q = min(v for _, v in q_vals)
    max_q = max(v for _, v in q_vals)
    q_detail_str = " / ".join(f"{k}({v}倍)" for k, v in q_vals)

    top3_prob_sum = round(h1["ai_win_prob"] + h2["ai_win_prob"] + h3["ai_win_prob"], 1)
    top3_vs_4th_gap = round(h3["ai_win_prob"] - (ranked_runners[3]["ai_win_prob"] if len(ranked_runners) >= 4 else 5.0), 1)
    has_solid_anchor = any((x["win_odds"] or 99) <= 9.5 for x in top3)
    too_many_bombs = sum(1 for x in top3 if (x["win_odds"] or 99) > 22.0) >= 2

    cold_pq = [p for p in pairs_meta if p["pq"] and 6.5 <= p["pq"] <= 28.0]
    has_semi_cold = any(10.0 <= (x["win_odds"] or 0) <= 26.0 for x in top3)
    pq_on = bool(cold_pq and (has_semi_cold or bias_state.get("confidence") == "🟡"))
    pq_items_str = ", ".join(f"{p['key']}@{p['pq']}倍" for p in cold_pq[:2])
    pq_txt = f"開啟（防線加補PQ：{pq_items_str}）" if pq_on else "關閉（集中3注連贏Q）"

    # 🟢 ACTION 條件：兼顧「較高命中率」與「值搏回報」
    # 1) Top3 合計勝率 >= 46% 且有 <=9.5 倍實力馬坐鎮（不買三隻大冷空氣飛）
    # 2) 3 注 Q 均價落在 11.0 ~ 65.0 倍甜區，且最低一注 >= 5.5 倍（中最低一注亦有近倍半至兩倍利潤）
    if (
        has_solid_anchor
        and not too_many_bombs
        and top3_prob_sum >= 46.0
        and top3_vs_4th_gap >= 1.5
        and 11.0 <= avg_q <= 65.0
        and min_q >= 5.5
    ):
        ordered_3 = sorted(top3, key=lambda x: int(x["hno"]))
        horses_txt = " 、 ".join(fmt_horse(x) for x in ordered_3)
        legs_inline = " / ".join(f"{p['key']} Q {p['q']}倍" for p in pairs_meta if p["q"])
        combo_str = f"3馬複式互串連贏Q（共3注）：{horses_txt} ｜ {legs_inline}"
        return {
            "status": "ACTION",
            "status_label": f"🟢 穩膽配值搏馬出擊(3注Q均價{avg_q}倍)",
            "bet_mode": "3馬複式互串連贏Q (共3注)" + (" + 動態PQ保護" if pq_on else ""),
            "bet_combo": combo_str,
            "pool_math": f"實賠檢核通過：{q_detail_str}｜均價 {avg_q} 倍(最低 {min_q} 倍)｜Top3勝率合計 {top3_prob_sum}%",
            "pq_switch": pq_txt,
        }

    # 🟡 MICRO 條件：不適合 3 注互串出擊時，尋找 1~2 注高命中×高值搏的小注（Q / PQ / WIN）
    micro_legs = []

    # 情境 1：有 1~2 注甜區連贏 Q（8.0 ~ 45.0 倍，且其中一駒為 Top2 主力）
    sweet_qs = [
        p for p in pairs_meta
        if p["q"] and 8.0 <= p["q"] <= 48.0 and (p["lo"]["ai_rank"] <= 2 or p["hi"]["ai_rank"] <= 2)
    ]
    # 情境 2：首選或次選本身是 6.0 ~ 18.0 倍高期望值半冷（單 W + 穩膽 PQ 雙保險 2 注）
    value_win = next(
        (
            x for x in top3[:2]
            if x["win_odds"] and 6.0 <= x["win_odds"] <= 18.5 and (x["ai_win_prob"] * x["win_odds"]) >= 108.0
        ),
        None,
    )
    # 情境 3：穩健高命中位置 PQ（5.5 ~ 22.0 倍）
    sweet_pqs = sorted(
        [p for p in pairs_meta if p["pq"] and 5.5 <= p["pq"] <= 22.0],
        key=lambda p: p["pq"],
    )

    if value_win and sweet_pqs:
        best_pq = sweet_pqs[0]
        micro_legs.append(f"獨贏WIN {fmt_horse(value_win)} (實賠 {value_win['win_odds']} 倍)")
        micro_legs.append(
            f"位置PQ {fmt_horse(best_pq['lo'])} - {fmt_horse(best_pq['hi'])} (實賠 {best_pq['pq']} 倍)"
        )
        mode_lbl = "半冷單W ＋ 穩健位置PQ (小注2注)"
        tag_lbl = f"🟡 半冷單W+PQ雙保險(2注)"
    elif len(sweet_qs) >= 2:
        for p in sweet_qs[:2]:
            micro_legs.append(f"連贏Q {fmt_horse(p['lo'])} - {fmt_horse(p['hi'])} (實賠 {p['q']} 倍)")
        avg_sq = round((sweet_qs[0]["q"] + sweet_qs[1]["q"]) / 2.0, 1)
        mode_lbl = "1膽拖2腳精選連贏Q (小注2注)"
        tag_lbl = f"🟡 精選2注連贏Q(均價{avg_sq}倍)"
    elif len(sweet_qs) == 1 and sweet_pqs:
        sq = sweet_qs[0]
        spq = sweet_pqs[-1]
        micro_legs.append(f"連贏Q {fmt_horse(sq['lo'])} - {fmt_horse(sq['hi'])} (實賠 {sq['q']} 倍)")
        micro_legs.append(f"位置PQ {fmt_horse(spq['lo'])} - {fmt_horse(spq['hi'])} (實賠 {spq['pq']} 倍)")
        mode_lbl = "1注精選Q ＋ 1注位置PQ保護 (小注2注)"
        tag_lbl = "🟡 精選Q+PQ攻守兼備(2注)"
    elif sweet_pqs:
        for p in sweet_pqs[:2]:
            micro_legs.append(f"位置PQ {fmt_horse(p['lo'])} - {fmt_horse(p['hi'])} (實賠 {p['pq']} 倍)")
        mode_lbl = f"高命中位置PQ輕注 (小注{len(micro_legs)}注)"
        tag_lbl = f"🟡 穩健位置PQ輕注({len(micro_legs)}注)"
    elif sweet_qs:
        sq = sweet_qs[0]
        micro_legs.append(f"連贏Q {fmt_horse(sq['lo'])} - {fmt_horse(sq['hi'])} (實賠 {sq['q']} 倍)")
        mode_lbl = "單注價值連贏Q冷擊 (小注1注)"
        tag_lbl = f"🟡 單注連贏Q狙擊({sq['q']}倍)"

    if micro_legs and top3_prob_sum >= 38.0:
        return {
            "status": "MICRO",
            "status_label": tag_lbl,
            "bet_mode": mode_lbl,
            "bet_combo": " ＋ ".join(micro_legs[:2]),
            "pool_math": f"原Top3互串Q為 {q_detail_str}(均價{avg_q}倍/最高{max_q}倍)，改取 {len(micro_legs[:2])} 注高勝算甜區注碼",
            "pq_switch": "開啟（含PQ注碼）" if any("PQ" in lg for lg in micro_legs[:2]) else "關閉",
        }

    return {
        "status": "PASS",
        "status_label": f"🔴 混戰或無甜區賠率觀望(Top3勝率{top3_prob_sum}%)",
        "bet_mode": "完全忍手不下注 (PASS)",
        "bet_combo": f"PASS（觀察馬：{fmt_horse(h1)} 、 {fmt_horse(h2)}；賠率或勝率優勢未達出擊標準）",
        "pool_math": f"Top3互串Q {q_detail_str}｜均價 {avg_q} 倍，未見高命中值搏甜位，嚴守紀律忍手",
        "pq_switch": "關閉",
    }


def analyze_inday_postmortem_quant(
    target_date: str,
    today_cards: list[dict],
    all_runs: list[dict],
    std_lookup: dict[tuple[str, int, str], dict],
    weather_row: dict,
) -> dict | None:
    """統計同賽日已完場次之真實檔位、走位與分段表現，客觀輸出場中滾動覆盤（⚪/🟡/🔴）8 欄預備資料。"""
    target_ymd = target_date.replace("/", "-")
    day_runs = [
        r for r in all_runs
        if norm_date(r.get("日期")) == target_date or str(r.get("日期", "")).strip() == target_ymd
    ]
    if not day_runs:
        return None

    card_by_brand = {str(c.get("烙號", "")).strip(): c for c in today_cards if c.get("烙號")}
    races_done: dict[int, list[dict]] = {}
    for r in day_runs:
        bno = str(r.get("烙號", "")).strip()
        c_row = card_by_brand.get(bno)
        rno = safe_int(c_row.get("場次") if c_row else None)
        if not rno:
            continue
        plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))))
        if plc and 1 <= plc <= 14:
            races_done.setdefault(rno, []).append({**r, "_plc": plc, "_card": c_row})

    done_rnos = sorted(rno for rno, items in races_done.items() if len(items) >= 4)
    if len(done_rnos) < 2:
        return None

    win_draws = []
    top2_draws = []
    outer_top2_races = 0
    inside_top2_races = 0
    front_win_cnt = 0
    closer_win_cnt = 0
    race_summaries = []

    for rno in done_rnos:
        items = sorted(races_done[rno], key=lambda x: x["_plc"])
        top3 = items[:3]
        w = top3[0]
        w_draw = safe_int(w.get("檔位") or w["_card"].get("實質檔位"), 6) or 6
        win_draws.append(w_draw)

        t2_draws = [safe_int(x.get("檔位") or x["_card"].get("實質檔位"), 6) or 6 for x in items[:2]]
        top2_draws.extend(t2_draws)
        if any(d >= 8 for d in t2_draws):
            outer_top2_races += 1
        if all(d <= 4 for d in t2_draws):
            inside_top2_races += 1

        pos_toks = [int(x) for x in re.findall(r"\b(\d{1,2})\b", str(w.get("沿途走位", "")))]
        w_early = pos_toks[0] if pos_toks else 5
        if w_early <= 3:
            front_win_cnt += 1
        elif w_early >= 6:
            closer_win_cnt += 1

        t3_txt = "・".join(
            f"{x['_card'].get('馬號', '')}{x.get('馬名', '')}({x.get('檔位') or x['_card'].get('實質檔位')}檔/走{x.get('沿途走位', '-')})"
            for x in top3
        )
        race_summaries.append(f"R{rno}: {t3_txt}")

    n_done = len(done_rnos)
    avg_win_draw = round(sum(win_draws) / n_done, 2)
    avg_top2_draw = round(sum(top2_draws) / max(1, len(top2_draws)), 2)

    # 判定橫向跑線與三級置信度
    if n_done >= 3 and (avg_win_draw >= 6.5 or outer_top2_races >= math.ceil(n_done * 0.75)):
        conf = "🔴"
        golden_lane = f"中外疊望空衝刺帶（頭{n_done}場冠軍平均{avg_win_draw}檔，{outer_top2_races}/{n_done}場連贏含8檔或以外）"
    elif n_done >= 2 and (avg_win_draw >= 6.2 or outer_top2_races == n_done):
        conf = "🟡"
        golden_lane = f"初步外移至中外疊2-4疊（頭{n_done}場冠軍平均{avg_win_draw}檔）"
    elif n_done >= 3 and (avg_win_draw <= 3.6 and inside_top2_races >= math.ceil(n_done * 0.66)):
        conf = "🔴"
        golden_lane = f"貼欄1-2疊黃金省位帶（頭{n_done}場冠軍平均{avg_win_draw}檔，內檔主導）"
    elif n_done >= 2 and avg_win_draw <= 3.8:
        conf = "🟡"
        golden_lane = f"初步偏利內欄1-2疊省位（頭{n_done}場冠軍平均{avg_win_draw}檔）"
    else:
        conf = "⚪"
        golden_lane = f"跑道發揮均衡（已完成{n_done}場冠軍平均{avg_win_draw}檔、連贏平均{avg_top2_draw}檔）"

    if front_win_cnt >= math.ceil(n_done * 0.7):
        pace_tendency = f"偏利前領/跟前（{front_win_cnt}/{n_done}場頭馬早段守前3位）"
    elif closer_win_cnt >= math.ceil(n_done * 0.6):
        pace_tendency = f"利有遮擋中後追衝刺（{closer_win_cnt}/{n_done}場頭馬留居6位或以後反勝）"
    else:
        pace_tendency = f"步速公平視臨場快慢（前領贏{front_win_cnt}場／居中後追贏{n_done - front_win_cnt}場）"

    max_card_r = max((safe_int(c.get("場次"), 1) or 1 for c in today_cards), default=10)
    last_done = done_rnos[-1]
    scope_label = f"R1-R{last_done}" if last_done < max_card_r else f"全日R1-R{last_done}總結"
    apply_from = f"適用 R{last_done + 1}-R{max_card_r}" if last_done < max_card_r else "全日完場歸檔"

    course_sample = str(today_cards[0].get("馬場欄位", "ST"))
    going_sample = str((weather_row or {}).get("草地掛牌", "好地") or "好地")
    wind_sample = str((weather_row or {}).get("直路風向風速", "--") or "--")

    override_txt = (
        f"【置信度：{conf}】｜【{apply_from}】｜"
        + (
            "啟動劇本3實測覆蓋：大幅鬆綁外檔扣分並調升跑線契合馬權重"
            if conf == "🔴"
            else ("鬆綁紙面檔位先驗，擴大受惠跑線候選馬權重" if conf == "🟡" else "維持幾何先驗持續觀察")
        )
        + f"｜風向:{wind_sample}"
    )

    return {
        "race_date": target_date,
        "scope_label": scope_label,
        "done_rnos": done_rnos,
        "confidence": conf,
        "apply_from": apply_from,
        "course_label": course_sample,
        "going": going_sample,
        "golden_lane": golden_lane,
        "pace_tendency": pace_tendency,
        "override_txt": override_txt,
        "bet_review": f"已核實 {scope_label} 官方賽果（{'；'.join(race_summaries[:4])}）",
        "race_summaries": race_summaries,
        "sheet_row_8col": [
            target_date,
            scope_label,
            course_sample,
            going_sample,
            golden_lane,
            pace_tendency,
            override_txt,
            f"雲端自動滾動覆盤（{'；'.join(race_summaries[:5])}）",
        ],
    }

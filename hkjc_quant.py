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

import hashlib
import math
import random
import re
from datetime import datetime
from statistics import median, stdev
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


def parse_beaten_lengths(margin_raw: Any, plc_raw: Any = "") -> float | None:
    """解析 HKJC 頭馬距離（如 '-', '鼻位', '1-1/4', '3/4', '5-1/2', '多位'）為浮點馬位數。"""
    plc_s = str(plc_raw or "").strip()
    if plc_s in ("1", "01", "1平", "DH1"):
        return 0.0
    s = str(margin_raw or "").strip()
    if not s:
        return None
    if s in ("-", "--", "0"):
        return 0.0 if plc_s in ("1", "01", "1平", "DH1") else None
    special_map = {
        "鼻位": 0.05,
        "鼻": 0.05,
        "短馬頭位": 0.10,
        "短頭": 0.10,
        "馬頭位": 0.20,
        "頭位": 0.20,
        "頸位": 0.30,
        "頸": 0.30,
        "多位": 12.0,
        "遙遙落後": 15.0,
    }
    for k, v in special_map.items():
        if k in s:
            return v
    m_mix = re.match(r"^(\d+)-(\d+)/(\d+)$", s)
    if m_mix:
        den = int(m_mix.group(3)) or 1
        return round(int(m_mix.group(1)) + int(m_mix.group(2)) / den, 2)
    m_frac = re.match(r"^(\d+)/(\d+)$", s)
    if m_frac:
        den = int(m_frac.group(2)) or 1
        return round(int(m_frac.group(1)) / den, 2)
    val = safe_float(s)
    return round(val, 2) if val is not None and val >= 0.0 else None


def compute_layoff_days(h_runs: list[dict], target_date: str) -> int | None:
    """計算距離上仗的休賽天數（掃描全部 target_date 前往績取最近日期，不依賴表列排序，零洩漏）。"""
    t_norm = norm_date(target_date)
    if not t_norm or not h_runs:
        return None
    try:
        dt_t = datetime.strptime(t_norm, "%Y/%m/%d")
    except ValueError:
        return None
    diffs: list[int] = []
    for run in h_runs:
        r_norm = norm_date(run.get("日期", ""))
        if not r_norm or r_norm >= t_norm:
            continue
        try:
            diff = (dt_t - datetime.strptime(r_norm, "%Y/%m/%d")).days
            if diff >= 0:
                diffs.append(diff)
        except ValueError:
            continue
    return min(diffs) if diffs else None


def parse_recent_vet_days(
    vet_txt: str,
    target_date: str,
    keywords: tuple[str, ...] | None = None,
) -> int | None:
    """從獸醫摘要解析最近一次紀錄距離 target_date 的天數（支援 DD/MM/YYYY 與 YYYY/MM/DD）。
    若傳入 keywords，優先僅解析包含關鍵字之分句，避免近期例行檢查覆蓋陳年舊傷日期。
    """
    t_norm = norm_date(target_date)
    if not t_norm or not vet_txt:
        return None
    try:
        dt_t = datetime.strptime(t_norm, "%Y/%m/%d")
    except ValueError:
        return None

    def _scan_dates(txt: str) -> list[int]:
        out: list[int] = []
        for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", txt):
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                try:
                    diff = (dt_t - datetime(y, mo, d)).days
                    if diff >= 0:
                        out.append(diff)
                except ValueError:
                    pass
        for m in re.finditer(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", txt):
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                try:
                    diff = (dt_t - datetime(y, mo, d)).days
                    if diff >= 0:
                        out.append(diff)
                except ValueError:
                    pass
        return out

    if keywords:
        clauses = [c.strip() for c in re.split(r"[|;\n；。]+", vet_txt) if c.strip()]
        matched_clauses = [c for c in clauses if any(k in c for k in keywords)]
        matched_dates = [d for c in matched_clauses for d in _scan_dates(c)]
        if matched_dates:
            return min(matched_dates)

    candidates = _scan_dates(vet_txt)
    return min(candidates) if candidates else None


def filter_records_before_date(
    records: list[dict],
    target_date: str,
    date_keys: tuple[str, ...] = ("日期", "試閘日期"),
) -> list[dict]:
    """只保留日期嚴格早於 target_date 的歷史紀錄（防賽後入庫或回測偷看未來）；缺少日期欄位的測試資料預設保留。"""
    t_norm = norm_date(target_date)
    if not t_norm:
        return list(records)
    out = []
    for rec in records:
        r_date = ""
        for dk in date_keys:
            val = rec.get(dk)
            if val:
                r_date = norm_date(val)
                if r_date:
                    break
        if (not r_date) or (r_date < t_norm):
            out.append(rec)
    return out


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


def _normalize_class_label(cls_raw: Any) -> str:
    s = str(cls_raw or "").strip()
    if not s:
        return ""
    num_map = {"1": "第一班", "2": "第二班", "3": "第三班", "4": "第四班", "5": "第五班"}
    if s in num_map:
        return num_map[s]
    if any(g in s.upper() for g in ("一級賽", "二級賽", "三級賽", "G1", "G2", "G3")):
        return "分級賽"
    return s


def compute_empirical_standards(
    std_rows: list[dict],
    all_runs: list[dict],
    before_date: str = "",
) -> dict[tuple[str, int, str], dict]:
    """整合《跑道標準與紀錄時間》與《歷季賽績庫》好地頭馬/三甲中位數，確保標準完賽秒數與標準末400秒數絕不空白。"""
    lookup: dict[tuple[str, int, str], dict] = {}
    eff_runs = filter_records_before_date(all_runs, before_date, ("日期",)) if before_date else all_runs

    def track_key(trk_txt: str) -> str:
        if is_awt_track(trk_txt):
            return "ST_AWT"
        if is_hv_track(trk_txt):
            return "HV_TURF"
        return "ST_TURF"

    for row in std_rows:
        tk = track_key(row.get("馬場跑道", ""))
        dist = safe_int(row.get("途程"), 0)
        cls = _normalize_class_label(row.get("班次", ""))
        if not dist or not cls:
            continue
        std_sec = safe_float(row.get("標準完賽秒數"))
        s400 = safe_float(row.get("標準末400秒數"))
        lookup[(tk, dist, cls)] = {
            "std_sec": std_sec if (std_sec and std_sec > 40) else None,
            "std_400": s400 if (s400 and 20.0 <= s400 <= 27.5) else None,
        }

    # 由歷季好地/好至快地前3名賽績計算實戰中位數補空（相容「好」「好/快」「好地」「好至快」「正常」）
    sec_buckets: dict[tuple[str, int, str], list[float]] = {}
    l400_buckets: dict[tuple[str, int, str], list[float]] = {}
    for r in eff_runs:
        plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))))
        if not plc or plc > 3:
            continue
        going = str(r.get("掛牌", "")).strip()
        if going:
            is_good = ("好" in going or "正常" in going) and not any(w in going for w in ("黏", "軟", "爛", "濕"))
            if not is_good:
                continue
        tk = track_key(r.get("馬場跑道", ""))
        dist = safe_int(r.get("途程"), 0)
        cls = _normalize_class_label(r.get("班次", ""))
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
    protest_demoted = False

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
        if idx <= 1:
            plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))), 99)
            if (
                plc
                and 2 <= plc <= 5
                and any(
                    k in inc
                    for k in ("抗議成立", "被貶為", "名次被貶", "裁定負於", "率先衝線", "率先過終點")
                )
            ):
                protest_demoted = True
                excused_recent = True
                excuse_note = f"近仗率先過終點惟抗議被貶(*{r.get('場次', '')}場:{inc[:26]})"
            elif any(
                k in inc
                for k in (
                    "受困", "未能望空", "勒避", "收慢避開", "走外疊", "沒有遮擋", "受阻",
                    "失蹄", "嚴重失蹄", "失去平衡", "嚴重擠迫", "大力觸碰", "受擠碰",
                )
            ):
                if plc and 2 <= plc <= 10:
                    excused_recent = True
                    if not excuse_note:
                        excuse_note = f"近仗受阻/失蹄可平反(*{r.get('場次', '')}場:{inc[:28]})"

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
        "protest_demoted": protest_demoted,
        "excuse_note": excuse_note,
        "is_unraced": len(h_runs) == 0,
    }


def _extract_surface_segment(text: str, prefix: str) -> str:
    """從混合賽道欄位文字（以 ｜ 分隔）擷取指定場地前綴（如「草地」「泥地」）的內容。"""
    target = f"{prefix}:"
    for seg in str(text or "").split("｜"):
        s = seg.strip()
        if s.startswith(target):
            return s[len(target):].strip()
    return ""


def parse_inday_bias_state(
    postmortem_rows: list[dict],
    target_date: str,
    race_no: int,
    venue_type: str = "",
) -> dict:
    """讀取同賽日最新且涵蓋目標場次的《賽後覆盤與跑道狀態》結論（⚪/🟡/🔴），並依場地隔離與精準語句解析偏移。"""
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

    row_course = str(latest.get("馬場/移欄", ""))
    ov = str(latest.get("劇本3覆蓋", ""))
    gl = str(latest.get("實測黃金跑線", ""))
    pb = str(latest.get("實測步速傾向", ""))

    if venue_type == "ST_AWT":
        if "泥地:" in gl:
            gl_seg = _extract_surface_segment(gl, "泥地")
            pb_seg = _extract_surface_segment(pb, "泥地")
            conf_src = gl_seg
        elif is_awt_track(row_course) and "草地" not in row_course:
            gl_seg, pb_seg, conf_src = gl, pb, ov
        else:
            return {
                **default_state,
                "source_race": str(latest.get("場次", "")),
                "override_note": "沙田全天候泥地獨立場地：不套用草地場中覆盤偏移",
            }
    elif venue_type in ("ST_TURF", "HV_TURF"):
        if is_awt_track(row_course) and "草地" not in row_course and "草地:" not in gl:
            return {
                **default_state,
                "source_race": str(latest.get("場次", "")),
                "override_note": "草地賽事不套用純泥地覆盤偏移",
            }
        gl_seg = _extract_surface_segment(gl, "草地") or gl
        pb_seg = _extract_surface_segment(pb, "草地") or pb
        conf_src = ov
    else:
        gl_seg = _extract_surface_segment(gl, "草地") or gl
        pb_seg = _extract_surface_segment(pb, "草地") or pb
        conf_src = ov

    conf = "🔴" if "🔴" in conf_src else ("🟡" if "🟡" in conf_src else "⚪")

    lane_src = gl_seg or ov
    if any(k in gl_seg for k in ("發揮均衡", "無明顯偏", "無顯著偏", "樣本不足", "不納入轉彎")):
        favor_outer = False
        favor_inside = False
    else:
        favor_outer = any(
            k in lane_src
            for k in ("外疊", "中疊", "中外疊", "外移", "外檔主導", "利外檔", "偏利外檔", "2-4疊", "3-5疊")
        )
        favor_inside = (not favor_outer) and any(
            k in lane_src
            for k in ("貼欄", "內欄", "1-2疊", "內檔主導", "利內檔", "偏利內檔", "貼欄內檔")
        )

    pace_src = pb_seg or ("" if (pb_seg == "" and venue_type == "ST_AWT") else ov)
    if "步速公平" in pb_seg or "步速均衡" in pb_seg:
        favor_front = False
        favor_closer = False
    else:
        favor_front = any(
            k in pace_src
            for k in ("偏利前領", "利前領", "前領佔優", "一放到底", "利放頭", "利跟前", "前領主導", "有利放頭")
        )
        favor_closer = (not favor_front) and any(
            k in pace_src
            for k in ("偏利後上", "利後上", "利後追", "利有遮擋", "後追佔優", "有利後上", "中後追衝刺", "利居中後追", "後追主導")
        )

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
    breezy = spd >= 15.0 or gst >= 20.0
    return {
        "wind_str": wind_raw,
        "speed_kmh": spd,
        "gust_kmh": gst,
        "is_strong": strong,
        "is_breezy": breezy,
        "is_headwind": is_headwind,
        "is_tailwind": is_tailwind,
    }


def compute_last400_profile(
    r_runs: list[dict],
    trials: list[dict],
    card: dict,
    prof: dict,
    std_lookup: dict[tuple[str, int, str], dict],
    venue_type: str,
    dist: int,
    r_class: str,
    std_400: float,
    enable_p0_surface_speed: bool = False,
) -> dict:
    """統計馬匹近仗尾400m平均秒數、平均速度(km/h)、步速標準化均速／峰值與波動度(std)。
    P0-1 升級：依同場地／相近途程加權，並融合全場總完成時間差與頭馬距離，防止谷草假快馬與包尾刷末段馬誤導。
    """
    raw_samples: list[float] = []
    norm_samples: list[float] = []
    sample_weights: list[float] = []
    same_surface_runs = 0
    best_time_ref = "未有同程完賽紀錄"

    for run in (r_runs or [])[:8]:
        l400 = safe_float(run.get("末400秒數"))
        fsec = safe_float(run.get("完賽秒數"))
        r_dist = safe_int(run.get("途程"), 0)
        r_trk_type = (
            "ST_AWT"
            if is_awt_track(run.get("馬場跑道", ""))
            else ("HV_TURF" if is_hv_track(run.get("馬場跑道", "")) else "ST_TURF")
        )
        r_cls = _normalize_class_label(run.get("班次", r_class))
        if r_trk_type == venue_type:
            same_surface_runs += 1
        if (
            r_dist == dist
            and r_trk_type == venue_type
            and run.get("完成時間")
            and best_time_ref.startswith("未有")
        ):
            best_time_ref = f"{run.get('完成時間')} ({run.get('掛牌', '好')}/*{run.get('場次', '')}場)"

        if l400 and 20.5 <= l400 <= 26.8:
            raw_samples.append(l400)
            run_std_sec, run_std_400 = resolve_race_standard(
                std_lookup, r_trk_type, r_dist or dist, r_cls
            )
            scaled_400 = std_400 + (l400 - run_std_400)
            going_str = str(run.get("掛牌", ""))
            if fsec and run_std_sec and "好" in going_str:
                slow_excess = fsec - run_std_sec
                if slow_excess > 0.65:
                    scaled_400 += min(0.35, (slow_excess - 0.65) * 0.22)
            rank_400 = safe_int(run.get("同場末400排名"), 6) or 6
            if rank_400 <= 2:
                scaled_400 -= 0.06

            w_run = 1.0
            if enable_p0_surface_speed:
                if r_trk_type == venue_type:
                    w_surf = 1.00
                elif (r_trk_type == "ST_AWT") != (venue_type == "ST_AWT"):
                    w_surf = 0.50
                else:
                    w_surf = 0.65
                d_diff = abs((r_dist or dist) - dist)
                w_dist = 1.00 if d_diff <= 200 else (0.85 if d_diff <= 400 else 0.70)
                w_run = round(w_surf * w_dist, 3)

                # 防與既有 slow_excess 重複計分：僅以柔和頭馬距離過濾包尾刷末段假快馬
                beaten_l = parse_beaten_lengths(run.get("頭馬距離"), run.get("名次"))
                if beaten_l is not None:
                    if beaten_l <= 1.5:
                        scaled_400 -= 0.03
                    elif beaten_l >= 5.5:
                        scaled_400 += min(0.08, (beaten_l - 4.5) * 0.015)

            norm_samples.append(scaled_400)
            sample_weights.append(w_run)

    is_unraced = len(r_runs or []) == 0
    if norm_samples:
        raw_avg = sum(raw_samples) / len(raw_samples)
        if enable_p0_surface_speed:
            w_sum = sum(sample_weights) or 1.0
            norm_avg = sum(s * w for s, w in zip(norm_samples, sample_weights)) / w_sum
            rel_samples = [s for s, w in zip(norm_samples, sample_weights) if w >= 0.60]
            norm_best = min(rel_samples) if rel_samples else min(norm_samples)
            base_last400 = (
                norm_avg * 0.55 + norm_best * 0.45
                if len(norm_samples) >= 2
                else norm_avg
            )
        else:
            norm_avg = sum(norm_samples) / len(norm_samples)
            norm_best = min(norm_samples)
            base_last400 = (
                norm_avg * 0.55 + norm_best * 0.45
                if len(norm_samples) >= 2
                else norm_avg
            )
        if len(norm_samples) >= 2:
            raw_std = stdev(norm_samples)
            last400_std = max(0.18, min(0.55, raw_std))
        else:
            last400_std = 0.36
    else:
        trial_bonus = (
            -0.05
            if (len(trials or []) >= 2 and card.get("騎師親試") == "是")
            else 0.08
        )
        imp_bonus = -0.02 if prof.get("進口類別(PP/PPG)") == "PP" else 0.05
        raw_avg = std_400 + 0.35
        norm_avg = std_400 + 0.32 + trial_bonus + imp_bonus
        norm_best = norm_avg
        base_last400 = norm_avg
        last400_std = 0.45 if is_unraced else 0.36

    raw_avg_round = round(raw_avg, 2)
    raw_best_round = round(min(raw_samples), 2) if raw_samples else raw_avg_round
    avg_speed_kmh = round((400.0 / max(18.0, raw_avg)) * 3.6, 1)

    return {
        "sample_count": len(norm_samples),
        "same_surface_runs": same_surface_runs,
        "raw_avg_last400": raw_avg_round,
        "raw_best_last400": raw_best_round,
        "avg_speed_kmh": avg_speed_kmh,
        "norm_avg_last400": round(norm_avg, 2),
        "norm_best_last400": round(norm_best, 2),
        "base_last400": round(base_last400, 3),
        "last400_std": round(last400_std, 3),
        "best_time_ref": best_time_ref,
    }


VALID_STYLES = {"領放", "跟前", "居中", "後追"}


def normalize_tactical_overrides(
    raw_overrides: dict | None,
    valid_hnos: set[str] | None = None,
) -> dict:
    """正規化並安全限幅 Gemini 戰術回饋（pace_override + tactical_overrides），向下相容 list / dict 格式。"""
    empty = {"pace_override": "", "by_hno": {}, "active": False}
    if not isinstance(raw_overrides, dict):
        return empty

    raw_pace = str(raw_overrides.get("pace_override") or "").strip()
    pace_upper = raw_pace.upper()
    pace_override = ""
    if pace_upper in ("FAST", "NORMAL", "SLOW"):
        pace_override = pace_upper
    elif any(k in raw_pace for k in ("偏快", "快步速", "互燒", "消耗")):
        pace_override = "FAST"
    elif any(k in raw_pace for k in ("偏慢", "慢步速", "慢放", "拉鋸")):
        pace_override = "SLOW"
    elif any(k in raw_pace for k in ("正常", "均衡")):
        pace_override = "NORMAL"

    raw_items = raw_overrides.get("tactical_overrides")
    entries: list[tuple[str, dict]] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if isinstance(item, dict):
                h_raw = item.get("no") if item.get("no") is not None else item.get("horse_no")
                h_num = safe_int(re.sub(r"[^\d]", "", str(h_raw or "")), None)
                if h_num:
                    entries.append((str(h_num), item))
    elif isinstance(raw_items, dict):
        for k, v in raw_items.items():
            if isinstance(v, dict):
                h_num = safe_int(re.sub(r"[^\d]", "", str(k or "")), None)
                if h_num:
                    entries.append((str(h_num), v))

    by_hno: dict[str, dict] = {}
    for hno, spec in entries:
        if valid_hnos is not None and hno not in valid_hnos:
            continue
        early_raw = safe_float(spec.get("early_shift"), 0.0)
        early_shift = round(max(-3.5, min(3.5, early_raw if early_raw is not None else 0.0)), 2)

        st_raw = str(spec.get("style_override") or "").strip()
        style_ov = st_raw if st_raw in VALID_STYLES else ""

        pref_raw = spec.get("pref_lane")
        pref_lane = None
        if pref_raw is not None and str(pref_raw).strip() != "":
            p_int = safe_int(round(safe_float(pref_raw, 0.0) or 0.0), None)
            if p_int and p_int > 0:
                pref_lane = max(1, min(4, int(p_int)))

        fin_raw = safe_float(spec.get("finish_adj"), 0.0)
        finish_adj = round(max(-0.35, min(0.35, fin_raw if fin_raw is not None else 0.0)), 3)

        note = str(spec.get("note") or "").replace("||", " ").replace(":", "").strip()[:20]

        if early_shift != 0.0 or style_ov or pref_lane is not None or finish_adj != 0.0 or note:
            by_hno[hno] = {
                "early_shift": early_shift,
                "style_override": style_ov,
                "pref_lane": pref_lane,
                "finish_adj": finish_adj,
                "note": note,
            }

    return {
        "pace_override": pace_override,
        "by_hno": by_hno,
        "active": bool(pace_override or by_hno),
    }


def infer_tactical_overrides_from_ai_row(
    a_row: dict | None,
    r_cards: list[dict] | None = None,
) -> dict | None:
    """免改 Google Sheets 欄位：僅從已寫入之 AI 場次列反推步速 pace_override（不再回讀 R 欄疊數鎖死 MC 切入物理）。"""
    if not isinstance(a_row, dict) or not a_row:
        return None

    pace_txt = str(a_row.get("步速預判標籤") or "").strip()
    pace_ov = ""
    if any(k in pace_txt for k in ("偏快", "快步速", "互燒", "消耗")):
        pace_ov = "FAST"
    elif any(k in pace_txt for k in ("偏慢", "慢步速", "慢放", "拉鋸")):
        pace_ov = "SLOW"
    elif any(k in pace_txt for k in ("正常", "均衡")):
        pace_ov = "NORMAL"

    if not pace_ov:
        return None
    return {
        "pace_override": pace_ov,
        "tactical_overrides": [],
    }


def build_2d_positional_grid(
    runners_state: list[dict],
    geom: dict,
    dist: int,
    pace_regime: str,
    early_jitters: dict[str, float] | None = None,
    pref_lane_overrides: dict[str, int] | None = None,
    tuck_in_map: dict[str, bool] | None = None,
) -> dict[str, dict]:
    """建構全場互斥 2D 佔位網格 (縱向馬位 band × 橫向疊數 lane 1..4) 並偵測前車與封鎖鄰馬。"""
    venue_type = geom["venue_type"]
    is_st_1000 = venue_type == "ST_TURF" and dist == 1000
    spread = 0.68 if pace_regime == "FAST" else (0.52 if pace_regime == "SLOW" else 0.60)

    eff_turn_map: dict[str, float] = {}
    for rs in runners_state:
        hno = rs["hno"]
        jit = early_jitters.get(hno, 0.0) if early_jitters else 0.0
        eff_turn_map[hno] = (
            rs["avg_turn_pos"] * 0.65
            + rs["avg_early_pos"] * 0.35
            + rs["slow_gate_freq"] * 1.4
            + jit
        )

    ordered = sorted(
        runners_state,
        key=lambda rs: (
            eff_turn_map[rs["hno"]],
            -rs["draw"] if is_st_1000 else rs["draw"],
            int(rs["hno"]) if str(rs["hno"]).isdigit() else 99,
        ),
    )

    occupied: dict[tuple[int, int], str] = {}
    placed: dict[str, dict] = {}

    for p_idx, rs in enumerate(ordered):
        hno = rs["hno"]
        d = rs["draw"]
        st_name = rs["style"]
        my_eff = eff_turn_map[hno]
        pos_400m = round(p_idx * spread, 2)
        band_idx = int(round(pos_400m / 1.15))

        inner_faster_cnt = sum(
            1
            for x in ordered
            if x["hno"] != hno
            and x["draw"] < d
            and x["style"] in ("領放", "跟前")
            and eff_turn_map[x["hno"]] <= my_eff + 0.65
        )
        outer_faster_cnt = sum(
            1
            for x in ordered
            if x["hno"] != hno
            and x["draw"] > d
            and x["style"] in ("領放", "跟前")
            and eff_turn_map[x["hno"]] < my_eff - 0.50
        )

        if is_st_1000:
            if d >= 10:
                lane = 6.5
            elif d >= 6:
                lane = 4.6 + (d - 6) * 0.32
            else:
                lane = 2.0 + (d - 1) * 0.35
            # 直路避免完全重疊
            lane_slot = int(round(lane))
            while (band_idx, lane_slot) in occupied and lane_slot < 7:
                lane += 0.6
                lane_slot = int(round(lane))
            if (band_idx, lane_slot) in occupied:
                lane = max(1.6, lane - 0.6)
                lane_slot = int(round(lane))
            assigned_lane = float(round(lane, 2))
            occupied[(band_idx, lane_slot)] = hno
        else:
            long_run_to_turn = (
                (venue_type == "ST_TURF" and dist in (1400, 1600, 1800, 2000))
                or (venue_type == "HV_TURF" and dist == 1800)
            )
            allow_tuck = tuck_in_map.get(hno, False) if tuck_in_map is not None else long_run_to_turn
            if pref_lane_overrides and hno in pref_lane_overrides:
                pref = max(1, min(4, int(pref_lane_overrides[hno])))
            elif p_idx == 0 or (st_name == "領放" and inner_faster_cnt == 0):
                pref = 1
            elif st_name in ("領放", "跟前"):
                if inner_faster_cnt == 0:
                    pref = 1
                elif inner_faster_cnt == 1:
                    pref = 2
                else:
                    pref = 2 if (long_run_to_turn or allow_tuck) else 3
                if venue_type == "ST_AWT" and d >= 6 and pref == 1 and inner_faster_cnt >= 1:
                    pref = 2
            else:
                if d <= 3:
                    pref = 1
                elif d <= 8:
                    pref = 2
                else:
                    pref = 2 if (p_idx >= 5 or long_run_to_turn or allow_tuck) else 3
                if venue_type == "ST_AWT" and d >= 6 and pref == 1:
                    pref = 2

            assigned_slot = None
            if (band_idx, pref) not in occupied:
                assigned_slot = pref
            else:
                can_slide_in = (
                    (pref >= 3 and (st_name in ("居中", "後追") or allow_tuck))
                    or (pref == 2 and allow_tuck and not (venue_type == "ST_AWT" and d >= 6))
                )
                if can_slide_in and (band_idx, pref - 1) not in occupied:
                    assigned_slot = pref - 1
                elif allow_tuck and pref >= 2 and (band_idx + 1, 2) not in occupied:
                    band_idx = band_idx + 1
                    pos_400m = round(max(pos_400m + 0.55, band_idx * 1.15 - 0.15), 2)
                    assigned_slot = 2
                else:
                    for cand in range(pref + 1, 5):
                        if (band_idx, cand) not in occupied:
                            assigned_slot = cand
                            break
                    if assigned_slot is None:
                        for cand in range(pref - 1, 0, -1):
                            if (band_idx, cand) not in occupied:
                                assigned_slot = cand
                                break
                if assigned_slot is None:
                    assigned_slot = min(4, pref)

            occupied[(band_idx, assigned_slot)] = hno
            assigned_lane = float(assigned_slot)

        placed[hno] = {
            "hno": hno,
            "p_idx": p_idx,
            "band_idx": band_idx,
            "pos_400m": pos_400m,
            "lane_400": assigned_lane,
            "lane_slot": int(round(assigned_lane)),
            "inner_faster_cnt": inner_faster_cnt,
            "outer_faster_cnt": outer_faster_cnt,
        }

    # 結構化鄰馬偵測：正前車、遮擋、外側封鎖、內側受阻
    all_nodes = list(placed.values())
    for node in all_nodes:
        hno = node["hno"]
        pos_i = node["pos_400m"]
        lane_i = node["lane_400"]

        ahead_cands = []
        cover_found = False
        outer_blocker = None
        inner_blocker = None

        for other in all_nodes:
            if other["hno"] == hno:
                continue
            gap = pos_i - other["pos_400m"]  # > 0 代表 other 在前面
            dlane = other["lane_400"] - lane_i  # > 0 代表 other 在外側

            if 0.25 <= gap <= 2.60 and abs(dlane) <= 0.45:
                ahead_cands.append((gap, other["hno"]))
            if node["p_idx"] > 0 and 0.35 <= gap <= 3.20 and abs(dlane) <= 0.65:
                cover_found = True

            # 外側或內側平排封鎖檢查（other 相對自身在 -1.0 至 +1.6 馬位區間）
            long_diff = other["pos_400m"] - pos_i
            if -1.0 <= long_diff <= 1.6:
                if 0.55 <= dlane <= 1.45 and outer_blocker is None:
                    outer_blocker = other["hno"]
                if -1.45 <= dlane <= -0.55 and inner_blocker is None:
                    inner_blocker = other["hno"]

        if ahead_cands:
            ahead_cands.sort(key=lambda x: x[0])
            ahead_gap, horse_ahead_hno = ahead_cands[0]
        else:
            ahead_gap, horse_ahead_hno = None, None

        inner_blocked = (lane_i <= 1.2) or (inner_blocker is not None)
        node["horse_ahead_hno"] = horse_ahead_hno
        node["ahead_gap"] = round(ahead_gap, 2) if ahead_gap is not None else None
        node["has_cover"] = cover_found
        node["outer_blocker_hno"] = outer_blocker
        node["inner_blocked"] = inner_blocked
        node["wide_no_cover"] = bool((not is_st_1000) and lane_i >= 2.8 and (not cover_found))

    return placed


def compute_extra_distance_tax(
    lane_turn: float,
    lane_fin: float,
    has_cover: bool,
    geom: dict,
    dist: int,
    going: str,
    bias_state: dict,
    draw: int,
    bias_scale: float = 1.0,
) -> tuple[float, float]:
    """按彎道曲率、移欄配置與直路橫移斜線精算「走多路」米數與時間損耗(秒)。"""
    venue_type = geom["venue_type"]
    is_st_1000 = venue_type == "ST_TURF" and dist == 1000
    if is_st_1000:
        if draw >= 8:
            return 0.0, 0.0
        pen_s = 0.04 if geom["rail_code"] in ("C", "C+3") else 0.07
        return round(pen_s * 16.7, 2), pen_s

    if venue_type == "HV_TURF":
        eff_bend_rad = 0.95 if dist <= 1200 else (1.45 if dist <= 1800 else 1.85)
        lane_width = 1.35
    elif venue_type == "ST_AWT":
        eff_bend_rad = 0.90 if dist <= 1200 else 1.35
        lane_width = 1.30
    else:
        eff_bend_rad = 0.80 if dist <= 1600 else (1.20 if dist <= 2000 else 1.55)
        lane_width = 1.25

    bend_extra_m = max(0.0, lane_turn - 1.0) * lane_width * eff_bend_rad
    if has_cover:
        bend_extra_m *= 0.62
    if geom.get("worked_back") and has_cover and lane_turn >= 2.0:
        bend_extra_m *= 0.78
    if bias_state.get("active") and bias_state.get("favor_outer") and lane_fin >= 2.8 and bias_scale > 0.0:
        outer_relief = 0.22 * min(1.0, max(0.0, bias_scale))
        bend_extra_m *= (1.0 - outer_relief)

    delta_lane = abs(lane_fin - lane_turn)
    shift_m = (math.hypot(80.0, delta_lane * 1.5) - 80.0) + delta_lane * 0.45

    total_extra_m = round(bend_extra_m + shift_m, 2)
    extra_dist_sec = round(max(0.0, min(0.55, total_extra_m / 16.7)), 3)
    return total_extra_m, extra_dist_sec


def solve_straight_traffic(
    grid_map: dict[str, dict],
    adj_last400_map: dict[str, float],
    runners_by_hno: dict[str, dict],
    geom: dict,
    dist: int,
    going: str,
    is_st_1000: bool,
) -> dict[str, dict]:
    """解析直路「前車減速牆 × 外側平排封鎖」塞車損耗與最終望空疊數。"""
    venue_type = geom["venue_type"]
    is_wet_awt = venue_type == "ST_AWT" and any(k in str(going) for k in ("濕", "慢", "封", "重"))
    result: dict[str, dict] = {}

    for hno, node in grid_map.items():
        rs = runners_by_hno[hno]
        d = rs["draw"]
        st_name = rs["style"]
        lane_400 = node["lane_400"]
        pos_400m = node["pos_400m"]
        p_idx = node["p_idx"]
        my_l400 = adj_last400_map[hno]

        is_boxed_in = False
        traffic_delay = 0.0
        lane_fin = lane_400

        if is_st_1000:
            lane_fin = min(6.8, round(lane_400 + 0.5, 2))
            if d >= 10:
                tactic = f"{d}檔貼看台外欄順走"
            elif d >= 6:
                tactic = f"{d}檔中向外欄推進"
            else:
                tactic = f"{d}檔內側靠外移近主群"
        else:
            ahead_hno = node["horse_ahead_hno"]
            ahead_gap = node["ahead_gap"] or 9.9
            outer_blk = node["outer_blocker_hno"]
            inner_blk = node["inner_blocked"]

            if ahead_hno and ahead_hno in adj_last400_map:
                closing_speed = adj_last400_map[ahead_hno] - my_l400
                width_m = float(geom.get("width_m") or 24.0)
                is_st_wide_turf = (venue_type == "ST_TURF" and width_m >= 26.0)
                if is_st_wide_turf:
                    # 沙田闊跑道(A/A+3/B 欄，闊 26–30.5m、直路 430m)找位空間遠大於跑馬地窄彎
                    fade_wall = (closing_speed > 0.34) or (ahead_gap <= 0.95 and closing_speed > 0.14)
                    box_scale, box_cap = 0.68, 0.28
                elif venue_type in ("ST_TURF", "ST_AWT"):
                    fade_wall = (closing_speed > 0.27) or (ahead_gap <= 1.15 and closing_speed > 0.09)
                    box_scale, box_cap = 0.85, 0.34
                else:
                    fade_wall = (closing_speed > 0.22) or (ahead_gap <= 1.3 and closing_speed > 0.05)
                    box_scale, box_cap = 1.0, 0.42

                if fade_wall:
                    if outer_blk and inner_blk:
                        is_boxed_in = True
                        slow_pen = 0.05 if rs["slow_gate_freq"] >= 0.3 else 0.0
                        raw_delay = 0.17 + max(0.0, closing_speed) * 0.28 + slow_pen
                        traffic_delay = round(min(box_cap, raw_delay * box_scale), 3)
                        lane_fin = round(min(4.8, lane_400 + 1.3), 2)
                        tactic = f"{d}檔貼欄防前車減速塞車" if lane_400 <= 1.4 else f"{d}檔防前車轉弱受困遲望空"
                    elif not outer_blk:
                        traffic_delay = round(min(0.09, (0.04 + max(0.0, closing_speed) * 0.06) * box_scale), 3)
                        lane_fin = round(min(4.6, lane_400 + (1.1 if pos_400m >= 2.0 else 0.8)), 2)
                        tactic = f"{d}檔遮擋順移出外疊望空"
                    else:
                        traffic_delay = round(0.07 * box_scale, 3)
                        lane_fin = round(max(1.0, lane_400 - 0.6), 2)
                        tactic = f"{d}檔外受封改借內欄楔位"
                else:
                    # 前車未明顯減速，順勢跟進望空
                    if lane_400 <= 1.4 and outer_blk and node["outer_faster_cnt"] >= 2:
                        traffic_delay = round(0.05 * box_scale, 3)
                        lane_fin = round(min(4.0, lane_400 + 0.9), 2)
                        tactic = f"{d}檔內欄省位待機移出"
                    else:
                        lane_fin = round(min(4.6, lane_400 + (0.6 if lane_400 >= 2.0 else 0.4)), 2)
                        tactic = f"{d}檔有遮擋順跟移出衝刺"
            else:
                if venue_type == "ST_AWT" and not is_wet_awt and lane_400 <= 1.4 and pos_400m >= 1.5:
                    traffic_delay = 0.06
                    lane_fin = round(lane_400 + 0.5, 2)
                    tactic = f"{d}檔內側避泥頭外移"
                elif p_idx == 0:
                    lane_fin = round(lane_400 + 0.2, 2)
                    tactic = f"{d}檔內側無快馬順切領放" if d > 5 else f"{d}檔順放守好位"
                elif node["wide_no_cover"]:
                    lane_fin = round(min(4.8, lane_400 + 0.5), 2)
                    tactic = f"{d}檔內側快馬頂住外疊走多路"
                else:
                    lane_fin = round(min(4.6, lane_400 + (0.5 if lane_400 >= 2.0 else 0.3)), 2)
                    tactic = (
                        f"{d}檔外疊望空免食泥"
                        if (venue_type == "ST_AWT" and lane_400 >= 2.0)
                        else (f"{d}檔順暢切入前列省位" if st_name in ("領放", "跟前") else f"{d}檔二疊望空直路發力")
                    )

        # 確保 R 欄分隔符安全（絕不含 ':' 或 '||'）
        tactic = tactic.replace("||", " ").replace(":", "").strip()[:22]

        result[hno] = {
            "is_boxed_in": is_boxed_in,
            "traffic_delay": traffic_delay,
            "lane_fin": lane_fin,
            "tactic": tactic,
        }
    return result


def run_monte_carlo_sim(
    runners_state: list[dict],
    base_adj_map: dict[str, float],
    profile_map: dict[str, dict],
    geom: dict,
    dist: int,
    going: str,
    pace_regime: str,
    wind_env: dict,
    bias_state: dict,
    target_date: str,
    race_no: int,
    n_trials: int = 300,
    pref_lane_overrides: dict[str, int] | None = None,
    lone_speed_mode: bool = False,
    bias_scale: float = 1.0,
) -> dict:
    """執行確定性 300 次蒙地卡羅多步速劇本模擬，量化塞車風險率、外疊率、走多路耗時與配對機率。"""
    lane_sig = ",".join(f"{k}:{v}" for k, v in sorted((pref_lane_overrides or {}).items()))
    seed_str = f"{target_date}|R{race_no}|{dist}|{geom['rail_code']}|{pace_regime}|{lane_sig}|{','.join(sorted(rs['hno'] for rs in runners_state))}"
    seed_int = int(hashlib.md5(seed_str.encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(seed_int)

    if pace_regime == "FAST":
        pace_choices = [("FAST", 0.60), ("NORMAL", 0.30), ("SLOW", 0.10)]
        pace_mix = "偏快60%/正常30%/偏慢10%"
    elif pace_regime == "SLOW":
        pace_choices = [("SLOW", 0.60), ("NORMAL", 0.30), ("FAST", 0.10)]
        pace_mix = "偏慢60%/正常30%/偏快10%"
    else:
        pace_choices = [("NORMAL", 0.55), ("FAST", 0.25), ("SLOW", 0.20)]
        pace_mix = "正常55%/偏快25%/偏慢20%"

    cum_p = []
    acc = 0.0
    for lbl, prob in pace_choices:
        acc += prob
        cum_p.append((acc, lbl))

    is_st_1000 = geom["venue_type"] == "ST_TURF" and dist == 1000
    is_st_long_straight = geom["venue_type"] in ("ST_TURF", "ST_AWT")
    venue_type_mc = geom["venue_type"]
    if venue_type_mc == "ST_TURF" and dist in (1400, 1600, 1800, 2000):
        base_tuck_prob = 0.72
    elif (venue_type_mc == "ST_TURF" and dist == 1200 and geom.get("width_m", 24.0) >= 26.0) or (
        venue_type_mc == "ST_AWT" and dist in (1650, 1800)
    ):
        base_tuck_prob = 0.55
    elif (venue_type_mc == "ST_TURF" and dist == 1200) or (venue_type_mc == "ST_AWT" and dist == 1200) or (
        venue_type_mc == "HV_TURF" and dist == 1800
    ):
        base_tuck_prob = 0.42
    else:
        base_tuck_prob = 0.25
    runners_by_hno = {rs["hno"]: rs for rs in runners_state}

    win_cnt = {rs["hno"]: 0 for rs in runners_state}
    top2_cnt = {rs["hno"]: 0 for rs in runners_state}
    top3_cnt = {rs["hno"]: 0 for rs in runners_state}
    boxed_cnt = {rs["hno"]: 0 for rs in runners_state}
    wide_cnt = {rs["hno"]: 0 for rs in runners_state}
    sum_extra_m = {rs["hno"]: 0.0 for rs in runners_state}
    sum_extra_s = {rs["hno"]: 0.0 for rs in runners_state}
    sum_traf_s = {rs["hno"]: 0.0 for rs in runners_state}

    qin_counts: dict[str, int] = {}
    qpl_counts: dict[str, int] = {}

    wind_strong_hw = bool(wind_env.get("is_strong") and wind_env.get("is_headwind"))
    wind_breezy_turn = bool(wind_env.get("is_breezy") and not is_st_1000)
    n = max(1, int(n_trials))

    for _ in range(n):
        u = rng.random()
        t_pace = "NORMAL"
        for thr, lbl in cum_p:
            if u <= thr:
                t_pace = lbl
                break

        early_jitters: dict[str, float] = {}
        tuck_in_map: dict[str, bool] = {}
        for rs in runners_state:
            hno = rs["hno"]
            j = rng.gauss(0.0, 0.65)
            sg = rs["slow_gate_freq"]
            if sg > 0 and rng.random() < (sg * 0.75):
                j += rng.uniform(1.6, 2.8)
            early_jitters[hno] = j
            if pref_lane_overrides and pref_lane_overrides.get(hno, 0) >= 3:
                tuck_in_map[hno] = False
            else:
                p_tuck = min(0.85, base_tuck_prob + (0.10 if rs["style"] in ("居中", "後追") else 0.0))
                tuck_in_map[hno] = rng.random() < p_tuck

        grid_map = build_2d_positional_grid(
            runners_state,
            geom,
            dist,
            t_pace,
            early_jitters=early_jitters,
            pref_lane_overrides=pref_lane_overrides,
            tuck_in_map=tuck_in_map,
        )

        # 步速與個人波動影響末 400m（嚴防與 base_adj_map 重複疊加單騎紅利）
        trial_l400: dict[str, float] = {}
        for rs in runners_state:
            hno = rs["hno"]
            st_name = rs["style"]
            node = grid_map[hno]
            pace_delta = 0.0
            if t_pace != pace_regime:
                # 轉換步速相較基準步速的邊際調整（沙田長直路慢步速紅利收斂）
                slow_lead_gain = -0.05 if is_st_long_straight else -0.09
                slow_close_pen = 0.05 if is_st_long_straight else 0.09
                def _pe(pr: str) -> float:
                    if pr == "FAST":
                        return -0.09 if st_name in ("居中", "後追") else (0.11 if st_name == "領放" else 0.0)
                    if pr == "SLOW":
                        return slow_lead_gain if node["p_idx"] <= 1 else (slow_close_pen if st_name == "後追" else 0.0)
                    return 0.0
                pace_delta = _pe(t_pace) - _pe(pace_regime)

            wind_delta = 0.0
            if wind_strong_hw:
                wind_delta = 0.14 if not node["has_cover"] else 0.02
            elif wind_breezy_turn and not node["has_cover"]:
                # 清勁風(15+ km/h)轉彎賽：對面直路或外疊無遮擋頂風消耗（2026/12/26 沙田實戰校準）
                wind_delta = 0.05

            sigma = max(0.28, profile_map[hno]["last400_std"] * 1.08)
            val = base_adj_map[hno] + pace_delta + wind_delta + rng.gauss(0.0, sigma)
            trial_l400[hno] = max(20.6, min(26.4, val))

        traf_map = solve_straight_traffic(
            grid_map, trial_l400, runners_by_hno, geom, dist, going, is_st_1000
        )

        finish_list: list[tuple[float, str]] = []
        for rs in runners_state:
            hno = rs["hno"]
            node = grid_map[hno]
            tr = traf_map[hno]
            extra_m, extra_s = compute_extra_distance_tax(
                node["lane_400"],
                tr["lane_fin"],
                node["has_cover"],
                geom,
                dist,
                going,
                bias_state,
                rs["draw"],
                bias_scale=bias_scale,
            )
            if tr["is_boxed_in"]:
                boxed_cnt[hno] += 1
            if node["wide_no_cover"]:
                wide_cnt[hno] += 1
            sum_extra_m[hno] += extra_m
            sum_extra_s[hno] += extra_s
            sum_traf_s[hno] += tr["traffic_delay"]

            bias_delta = 0.0
            if bias_state.get("active") and bias_scale > 0.0:
                w_mult = (0.08 if bias_state.get("confidence") == "🔴" else 0.05) * bias_scale
                if not is_st_1000:
                    if bias_state.get("favor_outer") and tr["lane_fin"] >= 2.8:
                        bias_delta -= w_mult
                    elif bias_state.get("favor_inside") and tr["lane_fin"] <= 2.2:
                        bias_delta -= w_mult * 0.8
                    elif bias_state.get("favor_inside") and rs["draw"] >= 8 and rs.get("is_steamer"):
                        bias_delta -= 0.04 * bias_scale
                if bias_state.get("favor_front") and rs["style"] in ("領放", "跟前"):
                    bias_delta -= w_mult * 0.7
                elif bias_state.get("favor_closer") and rs["style"] in ("居中", "後追"):
                    bias_delta -= w_mult * 0.7

            t_tot = (node["pos_400m"] * 0.095) + trial_l400[hno] + extra_s + tr["traffic_delay"] + bias_delta
            finish_list.append((t_tot, hno))

        finish_list.sort(key=lambda x: x[0])
        if finish_list:
            win_cnt[finish_list[0][1]] += 1
        top2 = [h for _, h in finish_list[:2]]
        top3 = [h for _, h in finish_list[:3]]
        for h in top2:
            top2_cnt[h] += 1
        for h in top3:
            top3_cnt[h] += 1

        if len(top2) == 2:
            a, b = sorted((int(top2[0]), int(top2[1])))
            pk = f"{a}-{b}"
            qin_counts[pk] = qin_counts.get(pk, 0) + 1
        for i in range(len(top3)):
            for j in range(i + 1, len(top3)):
                a, b = sorted((int(top3[i]), int(top3[j])))
                pk = f"{a}-{b}"
                qpl_counts[pk] = qpl_counts.get(pk, 0) + 1

    per_horse: dict[str, dict] = {}
    for rs in runners_state:
        hno = rs["hno"]
        boxed_pct = round(boxed_cnt[hno] * 100.0 / n, 1)
        wide_pct = round(wide_cnt[hno] * 100.0 / n, 1)
        clean_pct = round(max(0.0, 100.0 - boxed_pct - wide_pct), 1)
        avg_em = round(sum_extra_m[hno] / n, 1)
        avg_es = round(sum_extra_s[hno] / n, 3)
        avg_ts = round(sum_traf_s[hno] / n, 3)
        per_horse[hno] = {
            "mc_win_pct": round(win_cnt[hno] * 100.0 / n, 1),
            "mc_top2_pct": round(top2_cnt[hno] * 100.0 / n, 1),
            "mc_top3_pct": round(top3_cnt[hno] * 100.0 / n, 1),
            "boxed_in_pct": boxed_pct,
            "wide_trip_pct": wide_pct,
            "clean_trip_pct": clean_pct,
            "avg_extra_dist_m": avg_em,
            "avg_extra_dist_sec": avg_es,
            "avg_traffic_delay_sec": avg_ts,
            "avg_trip_loss_sec": round(avg_es + avg_ts, 3),
        }

    return {
        "trials": n,
        "pace_mix": pace_mix,
        "per_horse": per_horse,
        "mc_qin_probs": {k: round(v / n, 4) for k, v in qin_counts.items()},
        "mc_qpl_probs": {k: round(v / n, 4) for k, v in qpl_counts.items()},
    }


def filter_active_runners_and_recalc_draws(
    r_cards: list[dict],
    win_map: dict[str, float] | None = None,
) -> tuple[list[dict], list[dict]]:
    """偵測賽日臨場退賽馬（排位註明退出，或該場已開盤且有效賠率涵蓋 >=60% 出賽馬惟某駒缺席）並即時重算其餘馬匹實質檔位。"""
    if not r_cards:
        return [], []
    wm = win_map or {}
    n_cards = len(r_cards)
    # 僅當該場已有完整開盤（至少4駒且涵蓋>=60%出賽馬、同時少於總排位數）才啟動賠率缺席退賽偵測
    live_pool_complete = (
        len(wm) >= 4
        and len(wm) >= math.ceil(n_cards * 0.6)
        and len(wm) < n_cards
    )

    active_raw: list[dict] = []
    scratched: list[dict] = []
    scratched_actual_draws: list[int] = []

    for rc in r_cards:
        hno = str(safe_int(rc.get("馬號"), 0))
        marker_txt = f"{rc.get('馬名', '')} {rc.get('騎師', '')} {rc.get('實質檔位', '')}"
        is_explicit_scr = "退出" in marker_txt
        is_odds_scr = live_pool_complete and (hno not in wm)
        if is_explicit_scr or is_odds_scr:
            prev_d = safe_int(rc.get("實質檔位") or rc.get("原排檔"), 0) or 0
            if prev_d > 0:
                scratched_actual_draws.append(prev_d)
            scratched.append({
                "no": safe_int(hno, 0),
                "name": str(rc.get("馬名", "")).strip(),
                "draw": prev_d,
                "reason": "排位退出" if is_explicit_scr else "臨場賠率退出(SCR)",
            })
        else:
            active_raw.append(rc)

    if not active_raw:
        # 安全防護：絕不把整場清空
        return [dict(rc) for rc in r_cards], []

    if not scratched_actual_draws:
        return [dict(rc) for rc in active_raw], scratched

    recalc_cards: list[dict] = []
    for rc in active_raw:
        c_copy = dict(rc)
        prev_d = safe_int(rc.get("實質檔位") or rc.get("原排檔"), 0) or 0
        if prev_d > 0:
            shift = sum(1 for sd in scratched_actual_draws if 0 < sd < prev_d)
            c_copy["實質檔位"] = str(max(1, prev_d - shift))
        recalc_cards.append(c_copy)
    return recalc_cards, scratched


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
    tactical_overrides: dict | None = None,
    quant_opts: dict | None = None,
) -> dict:
    """對單一場次執行完整 v6.4 量化物理運算、勝率推導、實賠檢核與單邊檔位自檢。"""
    if not r_cards:
        raise ValueError(f"第 {race_no} 場無出賽排位資料")

    opts = quant_opts or {}
    win_map = parse_odds_cell_map((odds_row or {}).get("獨贏賠率(WIN)", ""))
    active_cards, scratched_runners = filter_active_runners_and_recalc_draws(r_cards, win_map)

    dist = safe_int(active_cards[0].get("途程"), 1200) or 1200
    r_class = str(active_cards[0].get("班次", "")).strip()
    course_label = str(active_cards[0].get("馬場欄位", "ST")).strip()
    weather_note = str((weather_row or {}).get("跑道及天氣備註", ""))

    geom = parse_rail_geometry(course_label, weather_note, dist)
    venue_type = geom["venue_type"]
    bias_scale_map = opts.get("bias_scale_map") or {}
    bias_scale = float(bias_scale_map.get(venue_type, 1.0)) if isinstance(bias_scale_map, dict) else 1.0
    is_st_1000 = venue_type == "ST_TURF" and dist == 1000

    going = (
        str((weather_row or {}).get("泥地掛牌", "好地"))
        if venue_type == "ST_AWT"
        else str((weather_row or {}).get("草地掛牌", "好地"))
    )
    if going in ("", "--"):
        going = "好地"

    std_sec, std_400 = resolve_race_standard(std_lookup, venue_type, dist, r_class)
    bias_state = parse_inday_bias_state(postmortem_rows, target_date, race_no, venue_type=venue_type)
    wind_env = parse_wind_environment(weather_row, venue_type)

    pla_map = parse_odds_cell_map((odds_row or {}).get("位置賠率(PLA)", ""))
    qin_matrix = parse_odds_cell_map((odds_row or {}).get("連贏完整矩陣(QIN_ALL)", ""))
    qpl_matrix = parse_odds_cell_map((odds_row or {}).get("位置Q完整矩陣(QPL_ALL)", ""))
    steam_raw = str((odds_row or {}).get("熱門變動與落飛提示", "") or "")

    # 解析落飛馬號集合（同時相容「🔥累積落飛」與「⚡臨場急落」）
    steamer_hnos: set[str] = set()
    drifter_hnos: set[str] = set()
    for m_st in re.finditer(r"(?:落飛|急落)[^|]*?(\d{1,2})號", steam_raw):
        steamer_hnos.add(str(int(m_st.group(1))))
    for m_dr in re.finditer(r"回飛[^|]*?(\d{1,2})號", steam_raw):
        drifter_hnos.add(str(int(m_dr.group(1))))

    # 第一輪：逐駒收集基本面、跑法與減磅數據
    pre_runners = []
    debutant_cnt = 0
    for rc in sorted(active_cards, key=lambda x: safe_int(x.get("馬號"), 99)):
        hno = str(safe_int(rc.get("馬號"), 0))
        hid = str(rc.get("horse_id", "")).strip()
        hprof = horse_map.get(hid, {})
        h_runs = filter_records_before_date(runs_by_hid.get(hid, []), target_date, ("日期",))
        h_trials = filter_records_before_date(trials_by_hid.get(hid, []), target_date, ("試閘日期", "日期"))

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
    tac_cfg = normalize_tactical_overrides(
        tactical_overrides,
        valid_hnos={r["hno"] for r in pre_runners},
    )
    tac_by_hno = tac_cfg["by_hno"]
    pref_lane_overrides = {
        h: v["pref_lane"] for h, v in tac_by_hno.items() if v.get("pref_lane") is not None
    }

    # 第三輪：2D 互斥佔位網格 + 尾400m均速檔案 + 基本面修正 + 直路塞車/走多路 + 300次蒙地卡羅多步速模擬
    runners_state = []
    for r in pre_runners:
        hno = r["hno"]
        ov = tac_by_hno.get(hno) or {}
        e_shift = ov.get("early_shift", 0.0)
        eff_style = ov.get("style_override") or r["style"]["style"]
        eff_early = round(max(1.0, min(14.0, r["style"]["avg_early_pos"] + e_shift)), 2)
        eff_turn = round(max(1.0, min(14.0, r["style"]["avg_turn_pos"] + e_shift)), 2)
        runners_state.append({
            "hno": hno,
            "draw": r["draw"],
            "style": eff_style,
            "avg_early_pos": eff_early,
            "avg_turn_pos": eff_turn,
            "slow_gate_freq": r["style"]["slow_gate_freq"],
            "is_steamer": r["is_steamer"],
        })
    runners_by_hno_state = {rs["hno"]: rs for rs in runners_state}

    # 第二輪：全場步速格局推演（依戰術覆寫後的跑法，若 AI 指定 pace_override 則直接採用）
    leaders = [rs for rs in runners_state if rs["style"] == "領放"]
    on_pacers = [rs for rs in runners_state if rs["style"] == "跟前"]
    lone_speed_mode = (len(leaders) <= 1 and len(on_pacers) <= 2)
    if tac_cfg["pace_override"]:
        pace_regime = tac_cfg["pace_override"]
        pace_tag_map = {
            "FAST": "偏快步速消耗局(AI戰術校準)",
            "SLOW": "慢步速控制局(AI戰術校準)",
            "NORMAL": "正常均衡步速(AI戰術校準)",
        }
        pace_tag = pace_tag_map[pace_regime]
    elif len(leaders) == 0 and len(on_pacers) <= 2:
        pace_regime = "SLOW"
        pace_tag = "慢步速控制局(利單騎領放/前中列)"
    elif len(leaders) >= 3 or (len(leaders) == 2 and len(on_pacers) >= 4):
        pace_regime = "FAST"
        pace_tag = f"偏快步速消耗局({len(leaders)}駒搶放·利遮擋後追)"
    else:
        pace_regime = "NORMAL"
        pace_tag = "正常均衡步速(視遮擋與跑線發揮)"

    inside_has_speed = any(
        rs["draw"] <= 5 and rs["style"] in ("領放", "跟前") for rs in runners_state
    )

    nominal_grid = build_2d_positional_grid(
        runners_state,
        geom,
        dist,
        pace_regime,
        pref_lane_overrides=pref_lane_overrides,
    )
    today_cls_rank = CLASS_RANK_MAP.get(r_class, 3.5)

    profile_map: dict[str, dict] = {}
    base_adj_map: dict[str, float] = {}
    prelim_meta: dict[str, dict] = {}

    enable_p0_surface_speed = bool(opts.get("enable_p0_surface_speed", False))
    enable_p0_scissor_layoff = bool(opts.get("enable_p0_scissor_layoff", True))

    for r in pre_runners:
        hno = r["hno"]
        st_name = runners_by_hno_state[hno]["style"]
        node = nominal_grid[hno]
        has_cover = node["has_cover"]
        p_idx = node["p_idx"]

        prof_stats = compute_last400_profile(
            r["runs"], r["trials"], r["card"], r["prof"],
            std_lookup, venue_type, dist, r_class, std_400,
            enable_p0_surface_speed=enable_p0_surface_speed,
        )
        profile_map[hno] = prof_stats
        base_last400 = prof_stats["base_last400"]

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
        adj += (actual_wt - 125.0) * 0.013
        if r["wt"]["delta_vs_last"] is not None and r["wt"]["delta_vs_last"] <= -5:
            adj -= 0.06
            highlights.append(f"驟減{abs(r['wt']['delta_vs_last'])}磅({r['wt']['summary']})")
        elif actual_wt >= 133 and (pace_regime == "FAST" or (wind_env["is_strong"] and wind_env["is_headwind"])):
            adj += 0.07
            risks.append(f"頂磅{actual_wt}磅遇消耗局")

        # 3) 真實風阻折算（強逆風＋清勁風轉彎賽無遮擋頂風）
        if wind_env["is_strong"] and wind_env["is_headwind"]:
            if not has_cover:
                adj += 0.18
                risks.append("直路強逆風無遮擋頂風")
            else:
                adj += 0.03
        elif wind_env.get("is_breezy") and not is_st_1000 and not has_cover:
            adj += 0.06
            risks.append("清勁風無遮擋頂風消耗")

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
        class_step_up = False
        if r["runs"]:
            last_cls_rank = CLASS_RANK_MAP.get(str(r["runs"][0].get("班次", "")).strip(), today_cls_rank)
            if today_cls_rank - last_cls_rank >= 0.8:
                adj -= 0.11
                highlights.append(f"降班作戰({r['runs'][0].get('班次')}→{r_class})")
            elif last_cls_rank - today_cls_rank >= 0.8:
                class_step_up = True
                adj += 0.08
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

        if r["style"].get("protest_demoted"):
            adj -= 0.14
            highlights.append(r["style"]["excuse_note"])
        elif r["style"]["excused_recent"]:
            adj -= 0.10
            highlights.append(r["style"]["excuse_note"])

        vet_txt = str(r["card"].get("獸醫摘要", "")).strip()
        w_odd = r["win_odds"]
        p_odd = r["pla_odds"]
        if enable_p0_scissor_layoff:
            # P0-2A：近期獸醫傷患 × 久休天數交叉動態懲罰（防久休傷癒馬被誤當鐵膽，亦不誤殺陳年舊傷）
            severe_vet_kw = ("流鼻血", "心律不正常", "不良於行", "韌帶", "骨折", "喘鳴")
            layoff_days = compute_layoff_days(r["runs"], target_date)
            vet_days = parse_recent_vet_days(vet_txt, target_date, keywords=severe_vet_kw) if vet_txt else None
            severe_vet = bool(
                vet_txt
                and any(k in vet_txt for k in severe_vet_kw)
            )
            if severe_vet:
                is_recent_vet = vet_days is None or vet_days <= 150
                if is_recent_vet and layoff_days is not None and layoff_days >= 60 and not j_trial:
                    adj += 0.18
                    risks.append(f"傷癒久休{layoff_days}日無親試({vet_txt[:16]})")
                elif is_recent_vet:
                    adj += 0.10
                    risks.append(f"近期獸醫紀錄留意({vet_txt[:20]})")
                else:
                    adj += 0.04
            elif layoff_days is not None and layoff_days >= 75 and fast_work <= 10 and not j_trial:
                fresh_stats = parse_record_stats(r["prof"].get("久休復出戰績"))
                if not (fresh_stats["starts"] >= 2 and fresh_stats["top3_rate"] >= 0.40):
                    adj += 0.07
                    risks.append(f"久休{layoff_days}日快操偏少無親試")

            # P0-2B：WIN/PLA 位置剪刀差聰明錢偵測（防 60x/12x 自然比例雜訊，鎖定 9–30x 但位置壓至 <=2.8x）
            if w_odd is not None and p_odd is not None and p_odd > 1.0:
                wp_ratio = w_odd / p_odd
                if 9.0 <= w_odd <= 30.0 and p_odd <= 2.2 and wp_ratio >= 4.8:
                    adj -= 0.10
                    highlights.append(f"位置剪刀差真錢(W{w_odd:.0f}/P{p_odd:.1f})")
                elif 10.0 <= w_odd <= 30.0 and p_odd <= 2.8 and wp_ratio >= 5.5:
                    adj -= 0.06
                    highlights.append(f"位置剪刀差留意(W{w_odd:.0f}/P{p_odd:.1f})")
        else:
            if vet_txt and any(k in vet_txt for k in ("流鼻血", "心律不正常", "不良於行", "喘鳴")):
                adj += 0.09
                risks.append(f"獸醫紀錄留意({vet_txt[:22]})")

        if r["is_steamer"]:
            if w_odd is None or w_odd <= 12.0:
                adj -= 0.11
                lbl_w = f"({w_odd:.1f}x)" if w_odd is not None else ""
                highlights.append(f"臨場真錢落飛支持{lbl_w}")
            elif w_odd <= 18.0:
                adj -= 0.05
                highlights.append(f"次冷落飛留意({w_odd:.1f}x·防早盤雜訊)")
            else:
                adj -= 0.02
        elif r["is_drifter"]:
            adj += 0.06 if (w_odd is not None and w_odd <= 10.0) else 0.04

        # 6) 步速錯配紅利 / 懲罰（依沙田長直路 vs 跑馬地短直路分流，且初升班／清勁風無遮擋領放不送紅利）
        is_st_venue = venue_type in ("ST_TURF", "ST_AWT")
        suppress_st_lead_bonus = is_st_venue and (
            class_step_up or (bool(wind_env.get("is_breezy")) and not has_cover)
        )
        pace_adj = 0.0
        if pace_regime == "FAST":
            if st_name in ("居中", "後追"):
                pace_adj = -0.10
            elif st_name == "領放":
                pace_adj = 0.11
                risks.append("快步速前領互燒消耗")
        elif pace_regime == "SLOW":
            if p_idx == 0:
                if not suppress_st_lead_bonus:
                    pace_adj = -0.06 if is_st_venue else -0.11
                    highlights.append("單騎順放賺慢步速")
            elif p_idx == 1:
                if not suppress_st_lead_bonus:
                    pace_adj = -0.03 if is_st_venue else -0.05
                    highlights.append("慢步速貼放佔先機")
            elif st_name == "後追":
                pace_adj = 0.04 if is_st_venue else 0.07
                risks.append("慢步速後追蝕形勢")
        elif lone_speed_mode:
            if p_idx == 0 and not suppress_st_lead_bonus:
                pace_adj = -0.05 if is_st_venue else -0.08
                highlights.append("單騎領放無人迫搶")
            elif p_idx == 1 and not suppress_st_lead_bonus:
                pace_adj = -0.02 if is_st_venue else -0.04
                highlights.append("少前領貼放賺形勢")
        adj += pace_adj

        # 7) Gemini 戰術回饋修正（finish_adj + 簡短戰術標籤）
        tac_ov = tac_by_hno.get(hno) or {}
        if tac_ov.get("finish_adj"):
            adj += tac_ov["finish_adj"]
        if tac_ov.get("note"):
            if tac_ov.get("finish_adj", 0.0) <= 0.0:
                highlights.append(f"AI戰術:{tac_ov['note']}")
            else:
                risks.append(f"AI戰術:{tac_ov['note']}")

        adj_last400_pre = max(20.6, min(26.4, base_last400 + adj))
        base_adj_map[hno] = adj_last400_pre
        prelim_meta[hno] = {
            "adj": adj,
            "pace_adj_sec": round(pace_adj, 3),
            "highlights": highlights,
            "risks": risks,
        }

    # 8) 沙田長直路硬核純末段速度 Top 2 加成（2026/12/26 沙田草地 A 欄實戰校準）
    if venue_type == "ST_TURF" and dist >= 1200 and base_adj_map:
        raced_l400 = sorted(
            (profile_map[h]["raw_avg_last400"], h)
            for h in base_adj_map
            if profile_map[h]["sample_count"] >= 1
        )
        if len(raced_l400) >= 4:
            med_raw_l400 = raced_l400[len(raced_l400) // 2][0]
            for raw_t, hno in raced_l400[:2]:
                if (med_raw_l400 - raw_t) >= 0.35:
                    has_cov = nominal_grid[hno]["has_cover"]
                    fin_boost = -0.10 if (wind_env.get("is_breezy") and has_cov) else -0.08
                    base_adj_map[hno] = round(max(20.6, base_adj_map[hno] + fin_boost), 3)
                    prelim_meta[hno]["adj"] = round(prelim_meta[hno]["adj"] + fin_boost, 3)
                    prelim_meta[hno]["highlights"].append(f"沙田長直路硬核末段Top2(均末{raw_t:.2f}s)")

    # 初出馬貝氏先驗錨定（Market-Anchored Prior Shrinkage）：
    # 1) 初出馬（sample_count == 0）無賽事時間樣本，錨定於「同場有往績馬中位數 + 0.15s」防虛快，並給予 60% 市場先驗
    # 2) 有往績馬（sample_count > 0）保留 100% 純物理夾限時間，市場融合統一於第四輪單次執行（杜絕雙重收斂）
    if base_adj_map:
        raced_vals = sorted(
            v for h, v in base_adj_map.items() if profile_map[h]["sample_count"] > 0
        )
        if raced_vals:
            raced_med = raced_vals[len(raced_vals) // 2]
            for hno in list(base_adj_map.keys()):
                if profile_map[hno]["sample_count"] == 0:
                    base_adj_map[hno] = max(base_adj_map[hno], raced_med + 0.15)

        vals_sorted = sorted(base_adj_map.values())
        med_base = raced_vals[len(raced_vals) // 2] if raced_vals else vals_sorted[len(vals_sorted) // 2]
        has_market_pre = sum(1 for r in pre_runners if r["win_odds"]) >= max(3, len(pre_runners) // 2)
        if has_market_pre and pre_runners:
            mkt_raw_pre = [1.0 / max(1.20, r["win_odds"] or 45.0) for r in pre_runners]
            mkt_sum_pre = sum(mkt_raw_pre) or 1.0
            mkt_probs_pre = [v / mkt_sum_pre for v in mkt_raw_pre]
            avg_mp = 1.0 / len(pre_runners)
            for r, mp in zip(pre_runners, mkt_probs_pre):
                hno = r["hno"]
                is_deb = profile_map[hno]["sample_count"] == 0
                phys_clamped = max(med_base - 0.65, min(med_base + 0.85, base_adj_map[hno]))
                if is_deb:
                    mkt_offset = max(-0.35, min(0.45, -0.30 * math.log(max(0.01, mp / avg_mp))))
                    base_adj_map[hno] = round(
                        max(20.6, min(26.4, 0.40 * phys_clamped + 0.60 * (med_base + mkt_offset))),
                        3,
                    )
                else:
                    base_adj_map[hno] = round(max(20.6, min(26.4, phys_clamped)), 3)
        else:
            for hno in list(base_adj_map.keys()):
                base_adj_map[hno] = round(max(med_base - 0.65, min(med_base + 0.85, base_adj_map[hno])), 3)

    # 基準劇本直路塞車解析（供 Q/R 確定性輸出使用）
    nominal_traffic = solve_straight_traffic(
        nominal_grid, base_adj_map, runners_by_hno_state, geom, dist, going, is_st_1000
    )

    # 300 次蒙地卡羅多步速劇本模擬（塞車率%、外疊率%、走多路米數/秒數、配對機率）
    mc_data = run_monte_carlo_sim(
        runners_state=runners_state,
        base_adj_map=base_adj_map,
        profile_map=profile_map,
        geom=geom,
        dist=dist,
        going=going,
        pace_regime=pace_regime,
        wind_env=wind_env,
        bias_state=bias_state,
        target_date=target_date,
        race_no=race_no,
        n_trials=300,
        pref_lane_overrides=pref_lane_overrides,
        lone_speed_mode=lone_speed_mode,
        bias_scale=bias_scale,
    )

    quant_runners = []
    for r in pre_runners:
        hno = r["hno"]
        d = r["draw"]
        st_name = runners_by_hno_state[hno]["style"]
        node = nominal_grid[hno]
        traf = nominal_traffic[hno]
        prof_stats = profile_map[hno]
        mc_h = mc_data["per_horse"][hno]
        pm = prelim_meta[hno]

        pos_400m = node["pos_400m"]
        lane_400 = node["lane_400"]
        lane_fin = traf["lane_fin"]
        has_cover = node["has_cover"]
        traffic_delay = traf["traffic_delay"]
        tactic = traf["tactic"]
        tac_note = (tac_by_hno.get(hno) or {}).get("note", "")
        if tac_note and not traf["is_boxed_in"]:
            clean_note = tac_note.replace("||", " ").replace(":", "").strip()
            if re.match(r"^\d+檔", clean_note):
                tactic = clean_note[:22]
            else:
                tactic = f"{d}檔{clean_note}"[:22]
        highlights = list(pm["highlights"])
        risks = list(pm["risks"])
        bias_adj = 0.0

        # 場中覆盤偏移平滑加權（依直路預期實際疊數 lane_fin 判定；設上限防止單邊封殺強勢外檔）
        if bias_state["active"] and bias_scale > 0.0:
            w_mult = (0.08 if bias_state["confidence"] == "🔴" else 0.05) * bias_scale
            if not is_st_1000:
                if bias_state["favor_outer"] and lane_fin >= 2.8:
                    bias_adj -= w_mult
                    highlights.append(f"預期直路移出{round(lane_fin, 1)}疊契合{bias_state['confidence']}跑線")
                elif bias_state["favor_inside"] and lane_fin <= 2.2:
                    bias_adj -= w_mult * 0.8
                elif (
                    bias_state["favor_inside"]
                    and d >= 8
                    and (mc_h["mc_top2_pct"] >= 22.0 or r["is_steamer"])
                ):
                    bias_adj -= 0.04 * bias_scale
                    highlights.append("高MC/落飛外檔豁免覆盤封殺")
            if bias_state["favor_front"] and st_name in ("領放", "跟前"):
                bias_adj -= w_mult * 0.7
            elif bias_state["favor_closer"] and st_name in ("居中", "後追"):
                bias_adj -= w_mult * 0.7

        extra_dist_m, lane_tax = compute_extra_distance_tax(
            lane_400, lane_fin, has_cover, geom, dist, going, bias_state, d,
            bias_scale=bias_scale,
        )

        # 蒙地卡羅走位風險/紅利標籤注入
        if mc_h["boxed_in_pct"] >= 28.0:
            risks.append(f"塞車受困風險高({mc_h['boxed_in_pct']:.0f}%)")
        if mc_h["wide_trip_pct"] >= 35.0:
            risks.append(f"外疊無遮擋走多路({mc_h['wide_trip_pct']:.0f}%·+{mc_h['avg_extra_dist_m']}m)")
        if mc_h["clean_trip_pct"] >= 72.0 and prof_stats["raw_avg_last400"] <= (std_400 + 0.15):
            highlights.append(f"走位順暢望空({mc_h['clean_trip_pct']:.0f}%)")

        adj_last400 = round(max(20.6, min(26.4, base_adj_map[hno] + bias_adj)), 2)
        t_total = round((pos_400m * 0.095) + adj_last400 + lane_tax + traffic_delay, 3)

        trip_sim = {
            "avg_last400": prof_stats["raw_avg_last400"],
            "raw_best_last400": prof_stats["raw_best_last400"],
            "avg_speed_kmh": prof_stats["avg_speed_kmh"],
            "norm_avg_last400": prof_stats["norm_avg_last400"],
            "norm_best_last400": prof_stats["norm_best_last400"],
            "adj_last400": adj_last400,
            "pace_adj_sec": pm["pace_adj_sec"],
            "last400_std": prof_stats["last400_std"],
            "sample_count": prof_stats["sample_count"],
            "extra_dist_m": mc_h["avg_extra_dist_m"],
            "extra_dist_sec": mc_h["avg_extra_dist_sec"],
            "traffic_delay_sec": mc_h["avg_traffic_delay_sec"],
            "trip_loss_sec": mc_h["avg_trip_loss_sec"],
            "nominal_extra_dist_m": extra_dist_m,
            "nominal_extra_dist_sec": round(lane_tax, 3),
            "nominal_traffic_delay": round(traffic_delay, 3),
            "boxed_in_pct": mc_h["boxed_in_pct"],
            "wide_trip_pct": mc_h["wide_trip_pct"],
            "clean_trip_pct": mc_h["clean_trip_pct"],
            "mc_win_pct": mc_h["mc_win_pct"],
            "mc_top2_pct": mc_h["mc_top2_pct"],
            "mc_top3_pct": mc_h["mc_top3_pct"],
            "horse_ahead": node["horse_ahead_hno"],
            "outer_blocker": node["outer_blocker_hno"],
            "is_boxed_nominal": traf["is_boxed_in"],
            "style": st_name,
            "tactic": tactic,
        }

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
            "best_time_ref": prof_stats["best_time_ref"],
            "trip_sim": trip_sim,
            "highlights": highlights[:4],
            "risks": risks[:3],
        })

    # 第四輪：55% MC 多劇本勝率 + 45% Softmax 物理勝率（溫度 0.42 經 40 場回測校準），再與去水市場實力先驗 45%/55% 融合
    min_t = min(x["t_total"] for x in quant_runners)
    temperature = float(opts.get("softmax_temp", 0.42))
    phys_raw = [math.exp(-(x["t_total"] - min_t) / temperature) for x in quant_runners]
    phys_sum = sum(phys_raw) or 1.0
    softmax_probs = [v / phys_sum for v in phys_raw]

    mc_raw = [max(0.002, x["trip_sim"]["mc_win_pct"] / 100.0) for x in quant_runners]
    mc_sum = sum(mc_raw) or 1.0
    mc_probs = [v / mc_sum for v in mc_raw]

    phys_probs = [0.55 * mp + 0.45 * sp for mp, sp in zip(mc_probs, softmax_probs)]
    p_sum = sum(phys_probs) or 1.0
    phys_probs = [v / p_sum for v in phys_probs]

    # 單次市場融合（無雙重收斂）：預設 45% 物理+MC / 55% 去水市場（回測驗證 Brier/LogLoss/ECE/ROI 全面優化）
    has_market = sum(1 for x in quant_runners if x["win_odds"]) >= max(3, len(quant_runners) // 2)
    if has_market:
        phys_w = float(opts.get("phys_market_weight", 0.45))
        mkt_w = 1.0 - phys_w
        mkt_raw = [1.0 / max(1.20, x["win_odds"] or 45.0) for x in quant_runners]
        mkt_sum = sum(mkt_raw) or 1.0
        mkt_probs = [v / mkt_sum for v in mkt_raw]
        blended = []
        for idx_r, (pp, mp) in enumerate(zip(phys_probs, mkt_probs)):
            w_odds = quant_runners[idx_r]["win_odds"] or 35.0
            n_hi = len(quant_runners[idx_r]["highlights"])
            is_stm = quant_runners[idx_r]["is_steamer"]
            # 大冷門 (>32倍) 除非有落飛或 >=2 項硬核平反/降班亮點，否則限制純公式虛高權重
            if w_odds > 32.0 and not is_stm and n_hi < 2:
                b_val = 0.30 * pp + 0.70 * mp
            else:
                b_val = phys_w * pp + mkt_w * mp
            blended.append(b_val)
    else:
        blended = phys_probs

    prob_gamma = float(opts.get("prob_gamma", 1.0))
    if prob_gamma != 1.0:
        blended = [max(1e-6, v) ** prob_gamma for v in blended]

    b_sum = sum(blended) or 1.0
    raw_pcts = [round((v / b_sum) * 100.0, 1) for v in blended]

    # 按綜合實力分數排序定出唯一名次 (1..N)，並將 T_total 微調對齊確保 Q 欄與 R 欄名次 100% 一致
    ranked_indices = sorted(
        range(len(quant_runners)),
        key=lambda i: (-blended[i], quant_runners[i]["t_total"], int(quant_runners[i]["hno"])),
    )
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

    # 彙總 2D 走位與蒙地卡羅焦點摘要（危險大熱、塞車名單、順暢望空受益馬、高EV連贏對）
    traffic_risks = sorted(
        [
            x for x in ranked_runners
            if x["trip_sim"]["boxed_in_pct"] >= 22.0 or x["trip_sim"]["wide_trip_pct"] >= 32.0
        ],
        key=lambda x: -(x["trip_sim"]["boxed_in_pct"] + x["trip_sim"]["wide_trip_pct"] * 0.7),
    )[:3]
    dangerous_fav = next(
        (
            f"{x['hno']}號{x['card'].get('馬名')}(W:{x['win_odds']}｜塞車{x['trip_sim']['boxed_in_pct']:.0f}%/外疊{x['trip_sim']['wide_trip_pct']:.0f}%)"
            for x in ranked_runners
            if x["win_odds"] and x["win_odds"] <= 4.5
            and (x["trip_sim"]["boxed_in_pct"] >= 30.0 or x["trip_sim"]["wide_trip_pct"] >= 40.0)
        ),
        "",
    )
    clean_trips = sorted(
        [x for x in ranked_runners if x["trip_sim"]["clean_trip_pct"] >= 65.0],
        key=lambda x: (x["trip_sim"]["avg_last400"], -x["trip_sim"]["clean_trip_pct"]),
    )[:3]

    # 計算 MC × Harville 配對 EV 榜
    prob_by_hno = {x["hno"]: max(0.005, x["ai_win_prob"] / 100.0) for x in ranked_runners}
    top_ev_pairs = []
    if qin_matrix:
        for pk, q_odds in qin_matrix.items():
            if "-" not in pk or not q_odds or q_odds < 6.0 or q_odds > 85.0:
                continue
            a_s, b_s = pk.split("-", 1)
            if a_s not in prob_by_hno or b_s not in prob_by_hno:
                continue
            pa, pb = prob_by_hno[a_s], prob_by_hno[b_s]
            harv = pa * (pb / max(0.05, 1.0 - pa)) + pb * (pa / max(0.05, 1.0 - pb))
            mc_qp = mc_data["mc_qin_probs"].get(pk, 0.0)
            est_p = 0.50 * harv + 0.50 * mc_qp
            ev = round(est_p * q_odds, 2)
            if ev >= 1.05 and mc_qp >= 0.02:
                top_ev_pairs.append({
                    "pair": pk,
                    "q_odds": q_odds,
                    "mc_q_pct": round(mc_qp * 100.0, 1),
                    "ev": ev,
                })
        top_ev_pairs.sort(key=lambda z: -z["ev"])
        top_ev_pairs = top_ev_pairs[:4]

    tac_fb_txt = ""
    if tac_cfg["active"]:
        parts_tf = []
        if tac_by_hno:
            parts_tf.append(f"{len(tac_by_hno)}駒")
        if tac_cfg["pace_override"]:
            parts_tf.append(f"步速{tac_cfg['pace_override']}")
        tac_fb_txt = f"已套用AI戰術修正({'·'.join(parts_tf)})"

    mc_summary = {
        "trials": mc_data["trials"],
        "pace_mix": mc_data["pace_mix"],
        "tactical_feedback": tac_fb_txt,
        "dangerous_fav": dangerous_fav,
        "top_traffic_risks": [
            f"{x['hno']}號{x['card'].get('馬名')}(塞{x['trip_sim']['boxed_in_pct']:.0f}%/外{x['trip_sim']['wide_trip_pct']:.0f}%/蝕{x['trip_sim']['trip_loss_sec']:.2f}s)"
            for x in traffic_risks
        ],
        "best_clean_trips": [
            f"{x['hno']}號{x['card'].get('馬名')}(均末{x['trip_sim']['avg_last400']}s/望空{x['trip_sim']['clean_trip_pct']:.0f}%)"
            for x in clean_trips
        ],
        "top_ev_pairs": top_ev_pairs,
    }

    # 第五輪：單邊檔位集中強制自檢（v6.3 / v6.4 核心紀律 #4）
    top3 = ranked_runners[:3]
    top3_draws = [x["draw"] for x in top3]
    draw_check_note = ""
    if all(d <= 4 for d in top3_draws):
        opp_candidates = [x for x in ranked_runners[3:] if x["draw"] >= 6]
        if opp_candidates:
            threat = opp_candidates[0]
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

    # 第五輪 B：跑法平衡與單騎領放防偷襲自檢（禁止慢步速/少前領局 3 匹全選純後追）
    if (lone_speed_mode or pace_regime == "SLOW") and all(
        x["style"]["style"] in ("居中", "後追") for x in top3
    ):
        pace_threat = next(
            (
                x for x in ranked_runners[3:]
                if x["style"]["style"] in ("領放", "跟前")
                and (x["win_odds"] or 99) <= 22.0
            ),
            None,
        )
        if pace_threat:
            if (top3[2]["ai_win_prob"] - pace_threat["ai_win_prob"]) <= 3.0:
                top3 = [top3[0], top3[1], pace_threat]
                draw_check_note += (
                    f"｜【跑法平衡自檢】防慢步速單騎領放，納入前領安全腳 "
                    f"{pace_threat['hno']}號{pace_threat['card'].get('馬名')}({pace_threat['draw']}檔)。"
                )
            else:
                draw_check_note += (
                    f"｜【跑法平衡警示】前3皆屬居中後追，須防前領馬 "
                    f"{pace_threat['hno']}號{pace_threat['card'].get('馬名')}({pace_threat['draw']}檔) 順放偷襲。"
                )

    # 第六輪：彩池數學實賠檢核與預設三態分流建議（整合 MC EV、危險大熱與嚴格 PASS 閘門）
    pool_eval = evaluate_pool_betting(
        top3=top3,
        ranked_runners=ranked_runners,
        qin_matrix=qin_matrix,
        qpl_matrix=qpl_matrix,
        debutant_cnt=debutant_cnt,
        bias_state=bias_state,
        mc_data={**mc_data, "summary": mc_summary},
        race_class=r_class,
        bias_scale=bias_scale,
    )

    # 預先組裝 18 欄標準 Q 與 R 字串（格式嚴格不變）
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
        "lone_speed_mode": lone_speed_mode,
        "wind_env": wind_env,
        "bias_state": bias_state,
        "debutant_cnt": debutant_cnt,
        "has_market": has_market,
        "steam_raw": steam_raw or "尚未有賠率異動",
        "top3_picks": top3,
        "ranked_runners": ranked_runners,
        "scratched_runners": scratched_runners,
        "mc_summary": mc_summary,
        "mc_data": mc_data,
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
    mc_data: dict | None = None,
    race_class: str = "",
    bias_scale: float = 1.0,
) -> dict:
    """根據用戶實戰偏好校準三態投注策略：
    - ACTION（穩中求勝・尊重 A1/A2/A3 核心制）：先按實力選最強 Top 3（完全容許 A1/A2/A3 實力馬入圍，不為谷高均價硬換冷門），
      需有穩健實力馬錨定命中率（Top3 勝率合計達標且含 <=9.5 倍主力），3 注 Q 均價落在 8.5~45 倍甜區、單注最低 >= 5.0 倍（避開盲追百倍空氣冷飛）。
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
            (
                x for x in ranked_runners[1:4]
                if (x["win_odds"] or 0) >= 8.0
                and len(x["highlights"]) >= 1
                and not ((x.get("trip_sim") or {}).get("sample_count", 1) == 0 and (x["win_odds"] or 99) > 18.0)
            ),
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
    pq_on = bool(cold_pq and (has_semi_cold or (bias_scale > 0.0 and bias_state.get("confidence") == "🟡")))
    pq_items_str = ", ".join(f"{p['key']}@{p['pq']}倍" for p in cold_pq[:2])
    pq_txt = f"開啟（防線加補PQ：{pq_items_str}）" if pq_on else "關閉（集中3注連贏Q）"

    # 整合蒙地卡羅 EV 與危險大熱提示
    mc_insight = ""
    best_ev_val = 0.0
    if isinstance(mc_data, dict):
        mc_sum = mc_data.get("summary") or {}
        mc_qin = mc_data.get("mc_qin_probs") or {}
        prob_map = {x["hno"]: max(0.005, x["ai_win_prob"] / 100.0) for x in ranked_runners}
        best_ev_txt = ""
        for p in pairs_meta:
            if not p["q"]:
                continue
            a_s = str(p["lo"]["hno"])
            b_s = str(p["hi"]["hno"])
            pa = prob_map.get(a_s, 0.05)
            pb = prob_map.get(b_s, 0.05)
            harv = pa * (pb / max(0.05, 1.0 - pa)) + pb * (pa / max(0.05, 1.0 - pb))
            mc_qp = mc_qin.get(p["key"], 0.0)
            ev = round((0.50 * harv + 0.50 * mc_qp) * p["q"], 2)
            p["ev"] = ev
            if ev > best_ev_val:
                best_ev_val = ev
                best_ev_txt = f"{p['key']} EV={ev}"
        notes = []
        if best_ev_txt:
            notes.append(f"MC×Harv最佳{best_ev_txt}")
        if mc_sum.get("dangerous_fav"):
            notes.append(f"高危熱:{mc_sum['dangerous_fav']}")
        if notes:
            mc_insight = "｜" + " / ".join(notes)

    # 嚴格 PASS 保護閘門（2026/12/23 實戰覆盤新增）
    is_class5 = ("第五班" in str(race_class)) or ("Class 5" in str(race_class))
    h1_boxed = (h1.get("trip_sim") or {}).get("boxed_in_pct", 0.0)
    h1_pos = h1.get("pos_400m", 2.0)
    h1_high_boxed = (h1_boxed >= 50.0 and h1_pos > 0.5)
    top2_q = get_pair_odds(qin_matrix, h1["hno"], h2["hno"])
    h3_mc_q = (h3.get("trip_sim") or {}).get("mc_top2_pct", 0.0)
    h3_has_edge = (h3_mc_q >= 15.0) or bool(h3.get("is_steamer"))

    # Gate C：核心雙熱過熱（<5.5倍）且第三選無足夠 MC 支撐或落飛，直接 PASS 拒硬拆冷腳
    if top2_q is not None and top2_q < 5.5 and not h3_has_edge:
        return {
            "status": "PASS",
            "status_label": f"🔴 核心雙熱過熱觀望(Q僅{top2_q}倍·拒硬拆冷腳)",
            "bet_mode": "完全忍手不下注 (PASS)",
            "bet_combo": f"PASS（雙熱 {fmt_horse(h1)}-{fmt_horse(h2)} Q僅{top2_q}倍，第三選無足夠MC/落飛支撐）",
            "pool_math": f"Top3互串Q {q_detail_str}｜核心對過熱且冷腳MC前二僅 {h3_mc_q:.1f}%，嚴守忍手{mc_insight}",
            "pq_switch": "關閉",
        }

    # 第五班改為高賠率狙擊模式：不放行 3 注全餐 ACTION，嚴控 1–2 注高賠 MICRO（Q 10–85倍 / PQ 5.5–35倍 / 半冷 W）
    allow_action = (not h1_high_boxed) and (not is_class5)

    # 🟢 ACTION 條件：兼顧「高命中率（尊重 A1/A2/A3 實力馬）」與「穩健正回報」
    # 1) Top3 合計勝率 >= 46% 且有 <=9.5 倍實力馬坐鎮（不買三隻大冷空氣飛）
    # 2) 3 注 Q 均價落在 8.5 ~ 45.0 倍甜區，且最低一注 >= 5.0 倍（中任何一注均回本並獲利 1.7~3+ 倍）
    if (
        allow_action
        and has_solid_anchor
        and not too_many_bombs
        and top3_prob_sum >= 46.0
        and top3_vs_4th_gap >= 1.5
        and 8.5 <= avg_q <= 45.0
        and min_q >= 5.0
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
            "pool_math": f"實賠檢核通過：{q_detail_str}｜均價 {avg_q} 倍(最低 {min_q} 倍)｜Top3勝率合計 {top3_prob_sum}%{mc_insight}",
            "pq_switch": pq_txt,
        }

    # Gate B：核心膽馬塞車率 >= 50%（非單騎領放）→ 若無足夠勝率＋望空配腳直接 PASS
    if h1_high_boxed:
        has_clean_leg = any(
            (x.get("trip_sim") or {}).get("clean_trip_pct", 0.0) >= 65.0 for x in (h2, h3)
        )
        if not (top3_prob_sum >= 44.0 and has_clean_leg):
            return {
                "status": "PASS",
                "status_label": f"🔴 核心高塞車風險觀望({h1['hno']}號塞車{h1_boxed:.0f}%)",
                "bet_mode": "完全忍手不下注 (PASS)",
                "bet_combo": f"PASS（核心 {fmt_horse(h1)} 塞車風險達 {h1_boxed:.0f}% 且缺望空配腳）",
                "pool_math": f"核心高受困風險({h1_boxed:.0f}%)＋Top3勝率 {top3_prob_sum}%，嚴守忍手觀望{mc_insight}",
                "pq_switch": "關閉",
            }

    # 🟡 MICRO 條件：不適合 3 注互串出擊時，尋找 1~2 注高命中×高值搏的小注；五班放寬上限專找高賠冷腳
    micro_legs = []

    def _leg_ok(x: dict) -> bool:
        ts_x = x.get("trip_sim")
        if not ts_x:
            return True
        return (ts_x.get("mc_top2_pct", 0.0) >= 8.0) or bool(x.get("is_steamer"))

    min_sweet_q = 10.0 if is_class5 else 8.0
    max_sweet_q = 85.0 if is_class5 else 48.0
    max_sweet_pq = 35.0 if is_class5 else 22.0
    min_micro_prob_sum = 35.0 if is_class5 else 38.0

    # 情境 1：有 1~2 注甜區連贏 Q（五班避開 <10x 過熱短飛，涵蓋 h1 拖冷腳或 h2-h3 反殺大熱）
    sweet_qs = sorted(
        [
            p for p in pairs_meta
            if p["q"] and min_sweet_q <= p["q"] <= max_sweet_q
            and (is_class5 or p["lo"]["ai_rank"] <= 2 or p["hi"]["ai_rank"] <= 2)
            and _leg_ok(p["lo"]) and _leg_ok(p["hi"])
        ],
        key=lambda p: (0 if (p["lo"]["ai_rank"] == 1 or p["hi"]["ai_rank"] == 1) else 1, -p["q"] if is_class5 else p["q"]),
    )
    # 情境 2：首選（ai_rank == 1）本身是 5.0 ~ 12.0 倍非回飛半冷穩膽（單 W + 穩膽 PQ 雙保險 2 注）
    value_win = next(
        (
            x for x in top3[:1]
            if x["win_odds"]
            and 5.0 <= x["win_odds"] <= 12.0
            and not x.get("is_drifter")
            and (x["ai_win_prob"] * x["win_odds"]) >= 108.0
            and ((x.get("trip_sim") or {}).get("boxed_in_pct", 0.0) < 40.0)
        ),
        None,
    )
    # 情境 3：穩健或高賠位置 PQ（優先包含核心主膽）
    sweet_pqs = sorted(
        [p for p in pairs_meta if p["pq"] and 5.5 <= p["pq"] <= max_sweet_pq],
        key=lambda p: (0 if (p["lo"]["ai_rank"] == 1 or p["hi"]["ai_rank"] == 1) else 1, -p["pq"] if is_class5 else p["pq"]),
    )

    if value_win and sweet_pqs:
        best_pq = sweet_pqs[0]
        micro_legs.append(f"獨贏WIN {fmt_horse(value_win)} (實賠 {value_win['win_odds']} 倍)")
        micro_legs.append(
            f"位置PQ {fmt_horse(best_pq['lo'])} - {fmt_horse(best_pq['hi'])} (實賠 {best_pq['pq']} 倍)"
        )
        mode_lbl = "五班半冷單W ＋ 高賠位置PQ (小注2注)" if is_class5 else "半冷單W ＋ 穩健位置PQ (小注2注)"
        tag_lbl = f"🟡 五班高賠狙擊·W+PQ(2注)" if is_class5 else "🟡 半冷單W+PQ雙保險(2注)"
    elif len(sweet_qs) >= 2:
        for p in sweet_qs[:2]:
            micro_legs.append(f"連贏Q {fmt_horse(p['lo'])} - {fmt_horse(p['hi'])} (實賠 {p['q']} 倍)")
        avg_sq = round((sweet_qs[0]["q"] + sweet_qs[1]["q"]) / 2.0, 1)
        mode_lbl = "五班高賠狙擊連贏Q (小注2注)" if is_class5 else "1膽拖2腳精選連贏Q (小注2注)"
        tag_lbl = f"🟡 五班高賠狙擊(2注Q均價{avg_sq}倍)" if is_class5 else f"🟡 精選2注連贏Q(均價{avg_sq}倍)"
    elif len(sweet_qs) == 1 and sweet_pqs:
        sq = sweet_qs[0]
        spq = sweet_pqs[-1]
        micro_legs.append(f"連贏Q {fmt_horse(sq['lo'])} - {fmt_horse(sq['hi'])} (實賠 {sq['q']} 倍)")
        micro_legs.append(f"位置PQ {fmt_horse(spq['lo'])} - {fmt_horse(spq['hi'])} (實賠 {spq['pq']} 倍)")
        mode_lbl = "五班高賠Q ＋ 位置PQ保護 (小注2注)" if is_class5 else "1注精選Q ＋ 1注位置PQ保護 (小注2注)"
        tag_lbl = f"🟡 五班高賠狙擊·Q+PQ(2注)" if is_class5 else "🟡 精選Q+PQ攻守兼備(2注)"
    elif sweet_pqs:
        for p in sweet_pqs[:2]:
            micro_legs.append(f"位置PQ {fmt_horse(p['lo'])} - {fmt_horse(p['hi'])} (實賠 {p['pq']} 倍)")
        mode_lbl = (f"五班高賠位置PQ狙擊 (小注{len(micro_legs)}注)" if is_class5 else f"高命中位置PQ輕注 (小注{len(micro_legs)}注)")
        tag_lbl = (f"🟡 五班高賠位置PQ({len(micro_legs)}注)" if is_class5 else f"🟡 穩健位置PQ輕注({len(micro_legs)}注)")
    elif sweet_qs:
        sq = sweet_qs[0]
        micro_legs.append(f"連贏Q {fmt_horse(sq['lo'])} - {fmt_horse(sq['hi'])} (實賠 {sq['q']} 倍)")
        mode_lbl = "五班單注高賠Q冷擊 (小注1注)" if is_class5 else "單注價值連贏Q冷擊 (小注1注)"
        tag_lbl = f"🟡 五班高賠Q狙擊({sq['q']}倍)" if is_class5 else f"🟡 單注連贏Q狙擊({sq['q']}倍)"

    if micro_legs and top3_prob_sum >= min_micro_prob_sum:
        note_prefix = f"五班高賠模式(禁3注全餐/避<10x短飛)｜" if is_class5 else ""
        return {
            "status": "MICRO",
            "status_label": tag_lbl,
            "bet_mode": mode_lbl,
            "bet_combo": " ＋ ".join(micro_legs[:2]),
            "pool_math": f"{note_prefix}原Top3互串Q為 {q_detail_str}(均價{avg_q}倍/最高{max_q}倍)，改取 {len(micro_legs[:2])} 注高值搏甜區注碼{mc_insight}",
            "pq_switch": "開啟（含PQ注碼）" if any("PQ" in lg for lg in micro_legs[:2]) else "關閉",
        }

    return {
        "status": "PASS",
        "status_label": f"🔴 混戰或無甜區賠率觀望(Top3勝率{top3_prob_sum}%)",
        "bet_mode": "完全忍手不下注 (PASS)",
        "bet_combo": f"PASS（觀察馬：{fmt_horse(h1)} 、 {fmt_horse(h2)}；賠率或勝率優勢未達出擊標準）",
        "pool_math": f"Top3互串Q {q_detail_str}｜均價 {avg_q} 倍，未見高命中值搏甜位，嚴守紀律忍手{mc_insight}",
        "pq_switch": "關閉",
    }


def _summarize_postmortem_surface(records: list[dict], include_conf_tag: bool = False) -> dict:
    """統計單一場地（草地或泥地）之跑線與步速傾向；沙田 1000m 直路賽及少於 10 匹馬之賽事自動剔除於轉彎檔位統計之外。"""
    n_all = len(records)
    turn_records = [rec for rec in records if (not rec["is_st1000"]) and (not rec.get("is_small_field"))]
    n_turn = len(turn_records)
    n_st1000 = sum(1 for rec in records if rec["is_st1000"])
    n_small = sum(1 for rec in records if (not rec["is_st1000"]) and rec.get("is_small_field"))

    win_draws = [rec["w_draw"] for rec in turn_records]
    top2_draws = [d for rec in turn_records for d in rec["t2_draws"]]
    outer_top2_races = sum(1 for rec in turn_records if any(d >= 8 for d in rec["t2_draws"]))
    inside_top2_races = sum(1 for rec in turn_records if all(d <= 4 for d in rec["t2_draws"]))
    front_win_cnt = sum(1 for rec in records if rec["w_early"] <= 3)
    closer_win_cnt = sum(1 for rec in records if rec["w_early"] >= 6)

    avg_win_draw = round(sum(win_draws) / n_turn, 2) if n_turn else None
    avg_top2_draw = round(sum(top2_draws) / max(1, len(top2_draws)), 2) if n_turn else None
    excl_parts = []
    if n_st1000 > 0:
        excl_parts.append(f"{n_st1000}場1000m直路")
    if n_small > 0:
        excl_parts.append(f"{n_small}場少於10駒賽事")
    excl_note = f"，已剔除{'、'.join(excl_parts)}" if excl_parts else ""

    if n_turn < 3:
        conf = "⚪"
        direction = "neutral"
        if n_st1000 > 0:
            golden_lane = f"直路1000m不納入轉彎檔位偏移（轉彎樣本{n_turn}場，未滿3場維持均衡觀察{excl_note}）"
        else:
            golden_lane = f"樣本不足（僅完成{n_turn}場轉彎賽，需滿3場方啟用偏移{excl_note}）"
    elif n_turn >= 4 and (avg_win_draw >= 6.5 or outer_top2_races >= math.ceil(n_turn * 0.75)):
        conf = "🔴"
        direction = "outer"
        golden_lane = f"中外疊望空衝刺帶（頭{n_turn}場轉彎冠軍平均{avg_win_draw}檔，{outer_top2_races}/{n_turn}場連贏含8檔或以外{excl_note}）"
    elif n_turn >= 3 and (avg_win_draw >= 6.2 or outer_top2_races >= math.ceil(n_turn * 0.75)):
        conf = "🟡"
        direction = "outer"
        golden_lane = f"初步外移至中外疊2-4疊（頭{n_turn}場轉彎冠軍平均{avg_win_draw}檔{excl_note}）"
    elif n_turn >= 4 and (avg_win_draw <= 3.6 and inside_top2_races >= math.ceil(n_turn * 0.66)):
        conf = "🔴"
        direction = "inside"
        golden_lane = f"貼欄1-2疊黃金省位帶（頭{n_turn}場轉彎冠軍平均{avg_win_draw}檔，內檔主導{excl_note}）"
    elif n_turn >= 3 and avg_win_draw <= 3.8:
        conf = "🟡"
        direction = "inside"
        golden_lane = f"初步偏利內欄1-2疊省位（頭{n_turn}場轉彎冠軍平均{avg_win_draw}檔{excl_note}）"
    else:
        conf = "⚪"
        direction = "neutral"
        golden_lane = f"跑道發揮均衡（已完成{n_turn}場轉彎冠軍平均{avg_win_draw}檔、連贏平均{avg_top2_draw}檔{excl_note}）"

    if include_conf_tag:
        golden_lane = f"{conf}{golden_lane}"

    if n_all == 0:
        pace_tendency = "樣本不足（0場）"
    elif front_win_cnt >= math.ceil(n_all * 0.7):
        pace_tendency = f"偏利前領/跟前（{front_win_cnt}/{n_all}場頭馬早段守前3位）"
    elif closer_win_cnt >= math.ceil(n_all * 0.6):
        pace_tendency = f"利有遮擋中後追衝刺（{closer_win_cnt}/{n_all}場頭馬留居6位或以後反勝）"
    else:
        pace_tendency = f"步速公平視臨場快慢（前領贏{front_win_cnt}場／居中後追贏{n_all - front_win_cnt}場）"

    return {
        "n_all": n_all,
        "n_turn": n_turn,
        "n_st1000": n_st1000,
        "n_small_field": n_small,
        "avg_win_draw": avg_win_draw,
        "avg_top2_draw": avg_top2_draw,
        "outer_top2_races": outer_top2_races,
        "inside_top2_races": inside_top2_races,
        "front_win_cnt": front_win_cnt,
        "closer_win_cnt": closer_win_cnt,
        "conf": conf,
        "direction": direction,
        "golden_lane": golden_lane,
        "pace_tendency": pace_tendency,
    }


def analyze_inday_postmortem_quant(
    target_date: str,
    today_cards: list[dict],
    all_runs: list[dict],
    std_lookup: dict[tuple[str, int, str], dict],
    weather_row: dict,
) -> dict | None:
    """統計同賽日已完場次之真實檔位、走位與分段表現（草地／泥地獨立，剔除 1000m 直路賽檔位污染），輸出場中滾動覆盤 8 欄預備資料。"""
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

    starters_by_rno: dict[int, int] = {}
    for c in today_cards:
        crno = safe_int(c.get("場次"))
        if crno:
            starters_by_rno[crno] = starters_by_rno.get(crno, 0) + 1

    done_rnos = sorted(
        rno for rno, items in races_done.items()
        if len(items) >= 4 and {1, 2}.issubset({x["_plc"] for x in items})
    )
    if len(done_rnos) < 2:
        return None

    turf_records: list[dict] = []
    awt_records: list[dict] = []
    race_summaries = []

    for rno in done_rnos:
        items = sorted(races_done[rno], key=lambda x: x["_plc"])
        c0 = items[0]["_card"]
        r_course = str(c0.get("馬場欄位", ""))
        r_dist = safe_int(c0.get("途程"), 0) or 0
        r_is_awt = is_awt_track(r_course)
        r_is_hv = is_hv_track(r_course)
        r_is_st1000 = (not r_is_awt) and (not r_is_hv) and (r_dist == 1000)

        top3 = items[:3]
        w = top3[0]
        w_draw = safe_int(w.get("檔位") or w["_card"].get("實質檔位"), 6) or 6
        t2_draws = [safe_int(x.get("檔位") or x["_card"].get("實質檔位"), 6) or 6 for x in items[:2]]
        pos_toks = [int(x) for x in re.findall(r"\b(\d{1,2})\b", str(w.get("沿途走位", "")))]
        w_early = pos_toks[0] if pos_toks else 5

        rec = {
            "rno": rno,
            "course": r_course,
            "dist": r_dist,
            "is_awt": r_is_awt,
            "is_st1000": r_is_st1000,
            "is_small_field": starters_by_rno.get(rno, len(items)) < 10,
            "w_draw": w_draw,
            "t2_draws": t2_draws,
            "w_early": w_early,
        }
        if r_is_awt:
            awt_records.append(rec)
        else:
            turf_records.append(rec)

        t3_txt = "・".join(
            f"{x['_card'].get('馬號', '')}{x.get('馬名', '')}({x.get('檔位') or x['_card'].get('實質檔位')}檔/走{x.get('沿途走位', '-')})"
            for x in top3
        )
        race_summaries.append(f"R{rno}: {t3_txt}")

    turf_stats = _summarize_postmortem_surface(turf_records, include_conf_tag=False)
    is_mixed = bool(turf_records and awt_records)
    awt_stats = _summarize_postmortem_surface(awt_records, include_conf_tag=is_mixed)

    turf_g = str((weather_row or {}).get("草地掛牌", "好地") or "好地")
    awt_g = str((weather_row or {}).get("泥地掛牌", "好地") or "好地")
    wind_sample = str((weather_row or {}).get("直路風向風速", "--") or "--")

    if is_mixed:
        primary = turf_stats
        course_sample = turf_records[0]["course"] or str(today_cards[0].get("馬場欄位", "ST"))
        going_sample = f"草:{turf_g}｜泥:{awt_g}"
        awt_gl_seg = (
            awt_stats["golden_lane"]
            if awt_stats["n_turn"] >= 3
            else f"⚪泥地獨立(已完{awt_stats['n_all']}場樣本不足)"
        )
        golden_lane = f"草地:{turf_stats['golden_lane']}｜泥地:{awt_gl_seg}"
        pace_tendency = (
            f"草地:{turf_stats['pace_tendency']}｜泥地:{awt_stats['pace_tendency']}"
            if awt_stats["n_all"] >= 2
            else f"草地:{turf_stats['pace_tendency']}"
        )
    elif awt_records:
        primary = awt_stats
        course_sample = awt_records[0]["course"] or str(today_cards[0].get("馬場欄位", "ST"))
        going_sample = awt_g
        golden_lane = awt_stats["golden_lane"]
        pace_tendency = awt_stats["pace_tendency"]
    else:
        primary = turf_stats
        course_sample = turf_records[0]["course"] if turf_records else str(today_cards[0].get("馬場欄位", "ST"))
        going_sample = turf_g
        golden_lane = turf_stats["golden_lane"]
        pace_tendency = turf_stats["pace_tendency"]

    conf = primary["conf"]
    direction = primary["direction"]

    max_card_r = max((safe_int(c.get("場次"), 1) or 1 for c in today_cards), default=10)
    last_done = done_rnos[-1]
    scope_label = f"R1-R{last_done}" if last_done < max_card_r else f"全日R1-R{last_done}總結"
    apply_from = f"適用 R{last_done + 1}-R{max_card_r}" if last_done < max_card_r else "全日完場歸檔"

    if conf == "🔴" and direction == "inside":
        ov_core = "啟動劇本3實測覆蓋：強化內欄省位帶權重（保留高MC/落飛外檔豁免）"
    elif conf == "🔴":
        ov_core = "啟動劇本3實測覆蓋：大幅鬆綁外檔扣分並調升中外疊跑線契合馬權重"
    elif conf == "🟡" and direction == "inside":
        ov_core = "初步偏利內欄省位帶，微調貼欄受惠馬權重"
    elif conf == "🟡":
        ov_core = "鬆綁紙面檔位先驗，擴大中外疊受惠跑線候選馬權重"
    else:
        ov_core = "維持幾何先驗持續觀察"

    mixed_note = "｜泥地獨立不套用草地偏移" if is_mixed else ""
    override_txt = f"【置信度：{conf}】｜【{apply_from}】｜{ov_core}{mixed_note}｜風向:{wind_sample}"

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
        "turf_stats": turf_stats,
        "awt_stats": awt_stats,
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

#!/usr/bin/env python3
"""HKJC v6.4 無洩漏歷史回測與勝率校準工具 (scripts/backtest.py)。

支援兩種資料來源：
  1. 離線 JSON（免 GCP 憑證）：`python3 scripts/backtest.py --input path/to/sheets_dump.json`
  2. 直連 Google Sheets（單次 values_batch_get 省配額）：`python3 scripts/backtest.py --dump-sheets data/raw/sheets_dump.json`

核心紀律：
  - 嚴格只使用 `日期 < 目標賽日` 的歷史往績、試閘與實戰標準時間。
  - 若啟用場中滾動覆盤（預設開啟），逐場只統計 `場次 < 目標場次` 的同日已完場賽果。
  - 同時輸出 Top1/Top3/Q/PQ 命中率、ACTION/MICRO/PASS 模擬實賠 ROI、Model vs Market Brier Score / Log-Loss 及 5 區間勝率校準表。
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hkjc_quant import (
    analyze_inday_postmortem_quant,
    analyze_race_quant,
    compute_empirical_standards,
    filter_records_before_date,
    get_pair_odds,
    norm_date,
    parse_odds_cell_map,
    safe_float,
    safe_int,
)

ALL_SHEET_TITLES = [
    "當日排位與晨操",
    "馬匹檔案",
    "歷季賽績庫",
    "試閘明細庫",
    "天氣與跑道監測",
    "賠率走勢與彩池快照",
    "跑道標準與紀錄時間",
    "賽後覆盤與跑道狀態",
    "AI場次分析建議",
]

CALIBRATION_BUCKETS = [
    ("0-5%", 0.0, 0.05),
    ("5-10%", 0.05, 0.10),
    ("10-20%", 0.10, 0.20),
    ("20-35%", 0.20, 0.35),
    ("35%+", 0.35, 1.01),
]


def load_sheets_from_json(path: str) -> dict[str, list[dict]]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("離線 JSON 必須為 {工作表名稱: [紀錄dict, ...]} 格式。")
    return {k: (v if isinstance(v, list) else []) for k, v in data.items()}


def load_sheets_from_google() -> dict[str, list[dict]]:
    from cloud_ai_analyst import batch_read_sheets, connect_spreadsheet

    ss = connect_spreadsheet()
    _, sheets = batch_read_sheets(ss, ALL_SHEET_TITLES)
    return sheets


def _parse_micro_legs(bet_combo: str) -> list[dict]:
    """從 pool_eval['bet_combo'] 拆解 1-2 注 MICRO 注碼（WIN / Q / PQ）。"""
    txt = str(bet_combo or "").strip()
    if not txt or txt.upper().startswith("PASS"):
        return []
    legs: list[dict] = []
    for seg in re.split(r"\s*[＋+]\s*", txt):
        s = seg.strip()
        if not s:
            continue
        if "獨贏" in s or "WIN" in s.upper():
            m = re.search(r"(\d{1,2})\s*號", s)
            if m:
                legs.append({"type": "WIN", "horses": [int(m.group(1))]})
            continue
        leg_type = "PQ" if ("PQ" in s.upper() or "位置Q" in s or "位置 Q" in s) else "Q"
        nums = [int(x) for x in re.findall(r"(\d{1,2})\s*號", s)]
        if len(nums) >= 2:
            legs.append({"type": leg_type, "horses": sorted(nums[:2])})
            continue
        m_pair = re.search(r"\b(\d{1,2})\s*[-－]\s*(\d{1,2})\b", s)
        if m_pair:
            a, b = int(m_pair.group(1)), int(m_pair.group(2))
            if a != b:
                legs.append({"type": leg_type, "horses": sorted([a, b])})
    return legs


def _pick_latest_odds_by_race(odds_rows: list[dict], target_date: str) -> dict[int, dict]:
    latest: dict[int, dict] = {}
    for o in odds_rows:
        if norm_date(o.get("賽日")) != target_date:
            continue
        rno = safe_int(o.get("場次"))
        if not rno:
            continue
        ts = str(o.get("擷取時間(HKT)", ""))
        is_open_only = str(o.get("odds_uid", "")).endswith("_OPEN")
        prev = latest.get(rno)
        if not prev:
            latest[rno] = o
        else:
            prev_open = str(prev.get("odds_uid", "")).endswith("_OPEN")
            if (prev_open and not is_open_only) or (ts >= str(prev.get("擷取時間(HKT)", "")) and not is_open_only):
                latest[rno] = o
    return latest


def _new_bucket_stats() -> dict:
    return {
        "races": 0,
        "top1_win": 0,
        "top3_win": 0,
        "top3_q": 0,
        "top3_pq": 0,
        "staked": 0.0,
        "returned": 0.0,
        "bet_hits": 0,
        "outsider_avoided": 0,
    }


def _finalize_bucket_stats(st: dict) -> dict:
    n = st["races"]
    staked = round(st["staked"], 2)
    returned = round(st["returned"], 2)
    roi_pct = round(((returned - staked) / staked) * 100.0, 1) if staked > 0 else 0.0
    return {
        **st,
        "staked": staked,
        "returned": returned,
        "net": round(returned - staked, 2),
        "roi_pct": roi_pct,
        "top1_win_pct": round((st["top1_win"] / n) * 100.0, 1) if n else 0.0,
        "top3_win_pct": round((st["top3_win"] / n) * 100.0, 1) if n else 0.0,
        "top3_q_pct": round((st["top3_q"] / n) * 100.0, 1) if n else 0.0,
        "top3_pq_pct": round((st["top3_pq"] / n) * 100.0, 1) if n else 0.0,
    }


def evaluate_backtest_dataset(
    all_sheets: dict[str, list[dict]],
    dates: list[str] | None = None,
    use_inday_bias: bool = True,
    quant_opts: dict | None = None,
) -> dict:
    """對多日賽事資料執行嚴格無洩漏量化回測，回傳命中率、實賠 ROI、校準度與分組明細。"""
    card_rows = all_sheets.get("當日排位與晨操") or []
    horse_list = all_sheets.get("馬匹檔案") or []
    all_runs = all_sheets.get("歷季賽績庫") or []
    all_trials = all_sheets.get("試閘明細庫") or []
    std_rows = all_sheets.get("跑道標準與紀錄時間") or []
    weather_rows = all_sheets.get("天氣與跑道監測") or []
    odds_rows = all_sheets.get("賠率走勢與彩池快照") or []

    horse_map = {str(r.get("horse_id", "")).strip(): r for r in horse_list if r.get("horse_id")}
    all_card_dates = sorted({norm_date(r.get("賽日")) for r in card_rows if norm_date(r.get("賽日"))})
    if dates:
        wanted = {norm_date(d) for d in dates if norm_date(d)}
        target_dates = [d for d in all_card_dates if d in wanted]
    else:
        target_dates = all_card_dates

    status_acc = {k: _new_bucket_stats() for k in ("ACTION", "MICRO", "PASS")}
    surface_acc: dict[str, dict] = {}
    class_acc: dict[str, dict] = {}
    date_acc: dict[str, dict] = {}
    cal_acc = {
        lbl: {"label": lbl, "count": 0, "sum_pred": 0.0, "sum_actual": 0.0}
        for lbl, _, _ in CALIBRATION_BUCKETS
    }

    total_brier = 0.0
    total_logloss = 0.0
    model_brier_on_mkt = 0.0
    model_logloss_on_mkt = 0.0
    mkt_brier = 0.0
    mkt_logloss = 0.0
    total_runners_eval = 0
    mkt_runners_eval = 0
    mkt_races_eval = 0
    overall = _new_bucket_stats()
    race_details: list[dict] = []

    for d in target_dates:
        today_cards = [r for r in card_rows if norm_date(r.get("賽日")) == d]
        if not today_cards:
            continue

        day_runs_all = [r for r in all_runs if norm_date(r.get("日期")) == d]
        if not day_runs_all:
            continue

        # 嚴格過濾日期 < d（無未來與當日洩漏）
        std_lookup = compute_empirical_standards(std_rows, all_runs, before_date=d)
        runs_by_hid: dict[str, list[dict]] = {}
        for r in filter_records_before_date(all_runs, d, ("日期",)):
            hid = str(r.get("horse_id", "")).strip()
            if hid:
                runs_by_hid.setdefault(hid, []).append(r)
        trials_by_hid: dict[str, list[dict]] = {}
        for t in filter_records_before_date(all_trials, d, ("試閘日期", "日期")):
            hid = str(t.get("horse_id", "")).strip()
            if hid:
                trials_by_hid.setdefault(hid, []).append(t)

        day_weather = sorted(
            [w for w in weather_rows if norm_date(w.get("賽日")) == d],
            key=lambda x: str(x.get("擷取時間(HKT)", "")),
            reverse=True,
        )
        w_latest = day_weather[0] if day_weather else {}
        odds_by_race = _pick_latest_odds_by_race(odds_rows, d)

        # 建立當日真實賽果對照表（horse_id 為主、烙號為輔）
        card_by_hid = {str(c.get("horse_id", "")).strip(): c for c in today_cards if c.get("horse_id")}
        card_by_brand = {str(c.get("烙號", "")).strip(): c for c in today_cards if c.get("烙號")}
        official_by_rno: dict[int, list[dict]] = {}
        for r in day_runs_all:
            hid = str(r.get("horse_id", "")).strip()
            bno = str(r.get("烙號", "")).strip()
            c_row = card_by_hid.get(hid) or card_by_brand.get(bno)
            if not c_row:
                continue
            rno = safe_int(c_row.get("場次"))
            plc = safe_int(re.sub(r"[^\d]", "", str(r.get("名次", ""))))
            if rno and plc and 1 <= plc <= 14:
                official_by_rno.setdefault(rno, []).append({**r, "_plc": plc, "_hno": safe_int(c_row.get("馬號"), 0)})

        done_rnos = sorted(rno for rno, items in official_by_rno.items() if len(items) >= 4)
        if not done_rnos:
            continue

        d_stats = date_acc.setdefault(d, _new_bucket_stats())
        for rno in done_rnos:
            r_cards = [c for c in today_cards if safe_int(c.get("場次")) == rno]
            if not r_cards:
                continue
            o_row = odds_by_race.get(rno, {})

            # 嚴格只用早於 rno 的同日已完場賽果建構場中覆盤（零未來洩漏）
            pm_rows: list[dict] = []
            if use_inday_bias:
                earlier_rnos = [er for er in done_rnos if er < rno]
                if len(earlier_rnos) >= 2:
                    earlier_cards = [c for c in today_cards if safe_int(c.get("場次")) in set(earlier_rnos)]
                    earlier_runs = [
                        r for er in earlier_rnos for r in official_by_rno[er]
                    ]
                    pm_q = analyze_inday_postmortem_quant(d, earlier_cards, earlier_runs, std_lookup, w_latest)
                    if pm_q:
                        cols = pm_q["sheet_row_8col"]
                        pm_rows = [{
                            "賽日": cols[0],
                            "場次": cols[1],
                            "馬場/移欄": cols[2],
                            "掛牌": cols[3],
                            "實測黃金跑線": cols[4],
                            "實測步速傾向": cols[5],
                            "劇本3覆蓋": cols[6],
                            "投注與失誤覆盤": cols[7],
                        }]

            q_res = analyze_race_quant(
                race_no=rno,
                r_cards=r_cards,
                horse_map=horse_map,
                runs_by_hid=runs_by_hid,
                trials_by_hid=trials_by_hid,
                std_lookup=std_lookup,
                weather_row=w_latest,
                odds_row=o_row,
                postmortem_rows=pm_rows,
                target_date=d,
                quant_opts=quant_opts,
            )

            off_sorted = sorted(official_by_rno[rno], key=lambda x: x["_plc"])
            win_item = off_sorted[0]
            win_hno = int(win_item["_hno"])
            top2_set = {int(x["_hno"]) for x in off_sorted[:2]}
            top3_set = {int(x["_hno"]) for x in off_sorted[:3]}
            official_win_odds = safe_float(win_item.get("獨贏賠率"))

            win_map = parse_odds_cell_map(o_row.get("獨贏賠率(WIN)", ""))
            qin_matrix = parse_odds_cell_map(o_row.get("連贏完整矩陣(QIN_ALL)", ""))
            qpl_matrix = parse_odds_cell_map(o_row.get("位置Q完整矩陣(QPL_ALL)", ""))

            ranked = q_res["ranked_runners"]
            top3_picks = [int(x["hno"]) for x in q_res["top3_picks"]]
            top3_pick_set = set(top3_picks)
            top1_hno = int(ranked[0]["hno"]) if ranked else 0

            is_top1_win = (top1_hno == win_hno)
            is_top3_win = (win_hno in top3_pick_set)
            is_top3_q = len(top2_set) == 2 and top2_set.issubset(top3_pick_set)
            is_top3_pq = len(top3_set & top3_pick_set) >= 2

            # 機率校準（Model vs Market）
            eps = 1e-6
            has_mkt_race = len(win_map) >= max(3, len(ranked) // 2)
            mkt_probs_map: dict[int, float] = {}
            if has_mkt_race:
                raw_m = {int(x["hno"]): 1.0 / max(1.20, win_map.get(str(x["hno"])) or 45.0) for x in ranked}
                sum_m = sum(raw_m.values()) or 1.0
                mkt_probs_map = {h: v / sum_m for h, v in raw_m.items()}
                mkt_races_eval += 1

            for x in ranked:
                h_int = int(x["hno"])
                p = max(eps, min(1.0 - eps, float(x["ai_win_prob"]) / 100.0))
                y = 1.0 if h_int == win_hno else 0.0
                b_i = (p - y) ** 2
                ll_i = -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
                total_brier += b_i
                total_logloss += ll_i
                total_runners_eval += 1
                for lbl, lo, hi in CALIBRATION_BUCKETS:
                    if lo <= p < hi:
                        cal_acc[lbl]["count"] += 1
                        cal_acc[lbl]["sum_pred"] += p
                        cal_acc[lbl]["sum_actual"] += y
                        break
                if has_mkt_race and h_int in mkt_probs_map:
                    model_brier_on_mkt += b_i
                    model_logloss_on_mkt += ll_i
                    mp = max(eps, min(1.0 - eps, mkt_probs_map[h_int]))
                    mkt_brier += (mp - y) ** 2
                    mkt_logloss += -(y * math.log(mp) + (1.0 - y) * math.log(1.0 - mp))
                    mkt_runners_eval += 1

            # 三態實賠模擬 ROI
            pe = q_res["pool_eval"]
            status = pe.get("status", "PASS")
            staked = 0.0
            returned = 0.0
            hit_bet = False
            outsider_avoided = False

            if status == "ACTION" and len(top3_picks) == 3:
                pairs = [
                    tuple(sorted((top3_picks[0], top3_picks[1]))),
                    tuple(sorted((top3_picks[0], top3_picks[2]))),
                    tuple(sorted((top3_picks[1], top3_picks[2]))),
                ]
                for a, b in pairs:
                    qv = get_pair_odds(qin_matrix, a, b)
                    if qv:
                        staked += 1.0
                        if {a, b} == top2_set:
                            returned += qv
                            hit_bet = True
            elif status == "MICRO":
                legs = _parse_micro_legs(pe.get("bet_combo", ""))
                for leg in legs:
                    if leg["type"] == "WIN":
                        h = leg["horses"][0]
                        wo = win_map.get(str(h)) or (official_win_odds if h == win_hno else None)
                        if wo:
                            staked += 1.0
                            if h == win_hno:
                                returned += wo
                                hit_bet = True
                    elif leg["type"] == "Q":
                        a, b = leg["horses"]
                        qv = get_pair_odds(qin_matrix, a, b)
                        if qv:
                            staked += 1.0
                            if {a, b} == top2_set:
                                returned += qv
                                hit_bet = True
                    elif leg["type"] == "PQ":
                        a, b = leg["horses"]
                        pqv = get_pair_odds(qpl_matrix, a, b)
                        if pqv:
                            staked += 1.0
                            if {a, b}.issubset(top3_set):
                                returned += pqv
                                hit_bet = True
            else:
                if (official_win_odds or 0.0) >= 12.0 or (not is_top3_win):
                    outsider_avoided = True

            vt = q_res["geometry"]["venue_type"]
            rc_cls = q_res["race_class"] or "未分類"
            surf_st = surface_acc.setdefault(vt, _new_bucket_stats())
            cls_st = class_acc.setdefault(rc_cls, _new_bucket_stats())
            st_st = status_acc.setdefault(status, _new_bucket_stats())

            for bucket in (overall, st_st, surf_st, cls_st, d_stats):
                bucket["races"] += 1
                bucket["top1_win"] += int(is_top1_win)
                bucket["top3_win"] += int(is_top3_win)
                bucket["top3_q"] += int(is_top3_q)
                bucket["top3_pq"] += int(is_top3_pq)
                bucket["staked"] += staked
                bucket["returned"] += returned
                bucket["bet_hits"] += int(hit_bet)
                bucket["outsider_avoided"] += int(outsider_avoided)

            race_details.append({
                "date": d,
                "race_no": rno,
                "venue_type": vt,
                "distance": q_res["distance"],
                "race_class": rc_cls,
                "status": status,
                "top3_picks": top3_picks,
                "official_top3": [int(x["_hno"]) for x in off_sorted[:3]],
                "win_odds": official_win_odds,
                "top1_win": is_top1_win,
                "top3_win": is_top3_win,
                "top3_q": is_top3_q,
                "top3_pq": is_top3_pq,
                "staked": round(staked, 2),
                "returned": round(returned, 2),
                "bias_source": pm_rows[0]["場次"] if pm_rows else "",
            })

    summary = _finalize_bucket_stats(overall)
    summary["total_races"] = summary["races"]
    summary["total_runners"] = total_runners_eval
    summary["brier_score"] = round(total_brier / total_runners_eval, 5) if total_runners_eval else 0.0
    summary["log_loss"] = round(total_logloss / total_runners_eval, 5) if total_runners_eval else 0.0
    summary["mkt_races"] = mkt_races_eval
    summary["model_brier_on_mkt"] = round(model_brier_on_mkt / mkt_runners_eval, 5) if mkt_runners_eval else 0.0
    summary["model_log_loss_on_mkt"] = round(model_logloss_on_mkt / mkt_runners_eval, 5) if mkt_runners_eval else 0.0
    summary["market_brier_score"] = round(mkt_brier / mkt_runners_eval, 5) if mkt_runners_eval else 0.0
    summary["market_log_loss"] = round(mkt_logloss / mkt_runners_eval, 5) if mkt_runners_eval else 0.0

    calibration = []
    ece_sum = 0.0
    for lbl, _, _ in CALIBRATION_BUCKETS:
        c = cal_acc[lbl]
        cnt = c["count"]
        avg_p = (c["sum_pred"] / cnt) * 100.0 if cnt else 0.0
        act_p = (c["sum_actual"] / cnt) * 100.0 if cnt else 0.0
        if cnt and total_runners_eval:
            ece_sum += (cnt / total_runners_eval) * abs(avg_p - act_p)
        calibration.append({
            "bucket": lbl,
            "count": cnt,
            "avg_pred_pct": round(avg_p, 2),
            "actual_win_pct": round(act_p, 2),
        })
    summary["calibration_ece_pct"] = round(ece_sum, 3)

    return {
        "dates": sorted(date_acc.keys()),
        "summary": summary,
        "status_stats": {k: _finalize_bucket_stats(v) for k, v in status_acc.items()},
        "surface_stats": {k: _finalize_bucket_stats(v) for k, v in sorted(surface_acc.items())},
        "class_stats": {k: _finalize_bucket_stats(v) for k, v in sorted(class_acc.items())},
        "by_date": {k: _finalize_bucket_stats(v) for k, v in sorted(date_acc.items())},
        "calibration": calibration,
        "races": race_details,
    }


def format_backtest_report(report: dict, verbose: bool = False) -> str:
    s = report["summary"]
    lines = [
        "=" * 64,
        f"📊 HKJC v6.4 無洩漏歷史回測報告（賽日數：{len(report['dates'])}｜總場數：{s['total_races']}）",
        "=" * 64,
        f"命中率：Top1贏馬 {s['top1_win']}/{s['total_races']} ({s['top1_win_pct']}%) | "
        f"Top3含頭馬 {s['top3_win_pct']}% | Top3中Q {s['top3_q_pct']}% | Top3中PQ {s['top3_pq_pct']}%",
        f"模擬ROI：總投入 {s['staked']}u | 總回報 {s['returned']}u | 淨利 {s['net']:+.2f}u ({s['roi_pct']:+.1f}%)",
        f"校準度：全場 Model Brier={s['brier_score']} / LogLoss={s['log_loss']} | "
        f"有賠率({s.get('mkt_races', 0)}場) Model={s.get('model_brier_on_mkt', 0.0)} / {s.get('model_log_loss_on_mkt', 0.0)} "
        f"vs Market={s['market_brier_score']} / {s['market_log_loss']}",
        "",
        "【三態分流表現】",
    ]
    for k in ("ACTION", "MICRO", "PASS"):
        st = report["status_stats"].get(k, {})
        if not st.get("races"):
            continue
        extra = f" | 避雷/爆冷:{st['outsider_avoided']}" if k == "PASS" else f" | 投入:{st['staked']}u 回報:{st['returned']}u ROI:{st['roi_pct']:+.1f}%"
        lines.append(
            f"  {k:6s}: {st['races']:2d}場 | Top1:{st['top1_win_pct']:5.1f}% | Top3中Q:{st['top3_q_pct']:5.1f}% | Top3中PQ:{st['top3_pq_pct']:5.1f}%{extra}"
        )

    lines.append("")
    lines.append("【場地分佈】")
    for k, st in report["surface_stats"].items():
        lines.append(f"  {k:8s}: {st['races']:2d}場 | Top1:{st['top1_win_pct']:5.1f}% | Top3中Q:{st['top3_q_pct']:5.1f}% | ROI:{st['roi_pct']:+.1f}%")

    if report.get("class_stats"):
        lines.append("")
        lines.append("【班次分佈】")
        for k, st in report["class_stats"].items():
            lines.append(
                f"  {k:8s}: {st['races']:2d}場 | Top1:{st['top1_win_pct']:5.1f}% | Top3中Q:{st['top3_q_pct']:5.1f}% | "
                f"Top3中PQ:{st['top3_pq_pct']:5.1f}% | ROI:{st['roi_pct']:+.1f}%"
            )

    if report.get("by_date"):
        lines.append("")
        lines.append("【逐日統計】")
        for k, st in report["by_date"].items():
            lines.append(
                f"  {k}: {st['races']:2d}場 | Top1:{st['top1_win_pct']:5.1f}% | Top3含頭:{st['top3_win_pct']:5.1f}% | "
                f"Top3中Q:{st['top3_q_pct']:5.1f}% | 投入:{st['staked']}u 回報:{st['returned']}u ROI:{st['roi_pct']:+.1f}%"
            )

    lines.append("")
    lines.append("【勝率校準區間 (Calibration)】")
    for b in report["calibration"]:
        lines.append(f"  {b['bucket']:7s}: 樣本 {b['count']:4d} | 預測均勝率 {b['avg_pred_pct']:5.2f}% | 實測勝率 {b['actual_win_pct']:5.2f}%")

    if verbose and report["races"]:
        lines.append("")
        lines.append("【逐場明細】")
        for r in report["races"]:
            tags = []
            if r["top1_win"]:
                tags.append("T1✅")
            if r["top3_q"]:
                tags.append("Q✅")
            elif r["top3_pq"]:
                tags.append("PQ✅")
            lines.append(
                f"  {r['date']} R{r['race_no']:02d} [{r['status']:6s}] {r['venue_type']} {r['distance']}m {r['race_class']} "
                f"| 選:{r['top3_picks']} vs 賽果:{r['official_top3']} (W:{r['win_odds'] or '-'}) "
                f"| {r['staked']}u->{r['returned']}u {' '.join(tags)}"
            )
    return "\n".join(lines)


ABLATION_PRESETS: list[tuple[str, bool, dict]] = [
    ("BASE", True, {}),
    ("NO_BIAS", False, {}),
    ("A1a_TEMP", True, {"softmax_temp": 0.46, "prob_gamma": 0.90}),
    ("A1b_BLEND", True, {"softmax_temp": 0.42, "phys_market_weight": 0.45}),
    ("A1_POOL", True, {"pool_v2": True}),
    ("A2a_ST_DAMP", True, {"bias_scale_map": {"HV_TURF": 1.0, "ST_TURF": 0.30, "ST_AWT": 0.40}}),
    ("A2b_HV_ONLY", True, {"bias_scale_map": {"HV_TURF": 1.0, "ST_TURF": 0.0, "ST_AWT": 0.0}}),
    ("B1_RECENCY", True, {"recency_decay": 0.78}),
    ("B2_FORM", True, {"enable_b2_form": True}),
    (
        "COMBO_A",
        True,
        {
            "softmax_temp": 0.46,
            "prob_gamma": 0.90,
            "pool_v2": True,
            "bias_scale_map": {"HV_TURF": 1.0, "ST_TURF": 0.30, "ST_AWT": 0.40},
        },
    ),
    (
        "COMBO_AB_TEMP",
        True,
        {
            "softmax_temp": 0.46,
            "prob_gamma": 0.90,
            "pool_v2": True,
            "bias_scale_map": {"HV_TURF": 1.0, "ST_TURF": 0.30, "ST_AWT": 0.40},
            "recency_decay": 0.78,
            "enable_b2_form": True,
        },
    ),
    (
        "COMBO_AB_BLEND",
        True,
        {
            "softmax_temp": 0.42,
            "phys_market_weight": 0.45,
            "pool_v2": True,
            "bias_scale_map": {"HV_TURF": 1.0, "ST_TURF": 0.30, "ST_AWT": 0.40},
            "recency_decay": 0.78,
            "enable_b2_form": True,
        },
    ),
]


def run_ablation_suite(
    all_sheets: dict[str, list[dict]],
    dates: list[str] | None = None,
) -> list[dict]:
    results: list[dict] = []
    for name, use_bias, opts in ABLATION_PRESETS:
        rep = evaluate_backtest_dataset(
            all_sheets,
            dates=dates,
            use_inday_bias=use_bias,
            quant_opts=opts or None,
        )
        results.append({
            "name": name,
            "use_inday_bias": use_bias,
            "quant_opts": dict(opts),
            "report": rep,
        })
    return results


def format_ablation_table(results: list[dict]) -> str:
    if not results:
        return "無消融實驗結果。"
    base_rep = next((r["report"] for r in results if r["name"] == "BASE"), results[0]["report"])
    bs = base_rep["summary"]
    base_brier = bs["brier_score"]
    base_ll = bs["log_loss"]

    lines = [
        "=" * 116,
        f"🧪 HKJC v6.4 A+B 消融矩陣回測（賽日：{len(base_rep['dates'])}｜總場：{bs['total_races']}｜"
        f"Market Brier={bs['market_brier_score']:.5f} / LL={bs['market_log_loss']:.5f}）",
        "=" * 116,
        f"{'Preset':<15} | {'T1%':>5} | {'T3W%':>5} | {'T3Q%':>5} | {'Brier (Δ)':>17} | {'LogLoss (Δ)':>17} | "
        f"{'ECE%':>5} | {'ACT(場/ROI)':>13} | {'MIC(場/ROI)':>13} | {'投入/淨利/ROI':>18}",
        "-" * 116,
    ]
    for item in results:
        r = item["report"]
        s = r["summary"]
        act = r["status_stats"].get("ACTION", {})
        mic = r["status_stats"].get("MICRO", {})
        db = s["brier_score"] - base_brier
        dl = s["log_loss"] - base_ll
        act_str = f"{act.get('races', 0):2d}/{act.get('roi_pct', 0.0):+6.1f}%"
        mic_str = f"{mic.get('races', 0):2d}/{mic.get('roi_pct', 0.0):+6.1f}%"
        tot_str = f"{s['staked']:4.1f}/{s['net']:+5.1f}/{s['roi_pct']:+5.1f}%"
        lines.append(
            f"{item['name']:<15} | {s['top1_win_pct']:5.1f} | {s['top3_win_pct']:5.1f} | {s['top3_q_pct']:5.1f} | "
            f"{s['brier_score']:.5f} ({db:+.5f}) | {s['log_loss']:.5f} ({dl:+.5f}) | "
            f"{s.get('calibration_ece_pct', 0.0):5.2f} | {act_str:>13} | {mic_str:>13} | {tot_str:>18}"
        )

    best2 = sorted(results, key=lambda x: (x["report"]["summary"]["brier_score"], x["report"]["summary"]["log_loss"]))[:2]
    lines.append("")
    lines.append("【Brier 最佳 2 組 — 5 區間勝率校準表】")
    for item in best2:
        s = item["report"]["summary"]
        lines.append(f"  ▸ {item['name']} (Brier={s['brier_score']:.5f} / LL={s['log_loss']:.5f} / ECE={s.get('calibration_ece_pct', 0.0):.2f}%)")
        for b in item["report"]["calibration"]:
            lines.append(f"    {b['bucket']:7s}: n={b['count']:3d} | 預測 {b['avg_pred_pct']:5.2f}% vs 實測 {b['actual_win_pct']:5.2f}%")

    for target_name in ("A1_POOL", "COMBO_AB_TEMP"):
        item = next((x for x in results if x["name"] == target_name), None)
        if not item:
            continue
        r = item["report"]
        lines.append("")
        lines.append(f"【{target_name} 場地與班次分佈】")
        surf_txt = " | ".join(
            f"{k}:{st['races']}場 Q{st['top3_q_pct']:.1f}% ROI{st['roi_pct']:+.1f}%"
            for k, st in r["surface_stats"].items()
        )
        cls_txt = " | ".join(
            f"{k}:{st['races']}場 Q{st['top3_q_pct']:.1f}% ROI{st['roi_pct']:+.1f}%"
            for k, st in r["class_stats"].items()
        )
        lines.append(f"  場地: {surf_txt}")
        lines.append(f"  班次: {cls_txt}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC v6.4 無洩漏歷史回測與機率校準工具")
    parser.add_argument("--input", default="", help="離線 Sheets JSON 快照路徑（免 GCP 憑證）")
    parser.add_argument("--dump-sheets", default="", help="從 Google Sheets 下載並另存離線 JSON 快照")
    parser.add_argument("--dates", default="", help="指定賽日（逗號分隔，如 2026/12/23,2026/12/26）")
    parser.add_argument("--no-inday-bias", action="store_true", help="停用逐場漸進式場中滾動覆盤")
    parser.add_argument("--ablation", action="store_true", help="執行 12 組 A+B 消融矩陣回測")
    parser.add_argument("--verbose", action="store_true", help="輸出逐場明細")
    parser.add_argument("--json-out", default="", help="將回測報告輸出至 JSON 檔案")
    args = parser.parse_args()

    if args.input:
        all_sheets = load_sheets_from_json(args.input)
    else:
        all_sheets = load_sheets_from_google()
        if args.dump_sheets:
            out_path = Path(args.dump_sheets)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(all_sheets, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"已匯出離線快照：{out_path}")

    date_list = [x.strip() for x in args.dates.split(",") if x.strip()] if args.dates else None
    if args.ablation:
        ab_results = run_ablation_suite(all_sheets, dates=date_list)
        print(format_ablation_table(ab_results))
        if args.json_out:
            out_p = Path(args.json_out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(ab_results, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"已寫入消融實驗 JSON 報告：{out_p}")
        return

    report = evaluate_backtest_dataset(
        all_sheets,
        dates=date_list,
        use_inday_bias=not args.no_inday_bias,
    )
    print(format_backtest_report(report, verbose=args.verbose))

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已寫入回測 JSON 報告：{out_p}")


if __name__ == "__main__":
    main()

import sys
import time
import types
import unittest

try:
    from build_dashboard import (
        build_official_race_result,
        parse_gemini_sim_400m,
        parse_win_prob_ranks,
        resolve_dashboard_target_date,
    )
except ModuleNotFoundError:
    _ga = types.ModuleType("google.auth")
    _go2 = types.ModuleType("google.oauth2")
    _gsa = types.ModuleType("google.oauth2.service_account")
    _g = types.ModuleType("google")
    _g.auth = _ga
    _g.oauth2 = _go2
    _go2.service_account = _gsa
    _gs = types.ModuleType("gspread")
    _gu = types.ModuleType("gspread.utils")
    _gu.rowcol_to_a1 = lambda r, c: f"A{r}"
    _req = types.ModuleType("requests")
    sys.modules.setdefault("google", _g)
    sys.modules.setdefault("google.auth", _ga)
    sys.modules.setdefault("google.oauth2", _go2)
    sys.modules.setdefault("google.oauth2.service_account", _gsa)
    sys.modules.setdefault("gspread", _gs)
    sys.modules.setdefault("gspread.utils", _gu)
    sys.modules.setdefault("requests", _req)
    from build_dashboard import (
        build_official_race_result,
        parse_gemini_sim_400m,
        parse_win_prob_ranks,
        resolve_dashboard_target_date,
    )

from cloud_ai_analyst import (
    assemble_18col_row,
    batch_read_sheets,
    build_race_dossier_dict,
    extract_tactical_feedback,
    merge_postmortem_llm_row,
)
from hkjc_quant import (
    analyze_inday_postmortem_quant,
    analyze_race_quant,
    build_2d_positional_grid,
    compute_empirical_standards,
    compute_extra_distance_tax,
    compute_last400_profile,
    evaluate_pool_betting,
    filter_active_runners_and_recalc_draws,
    filter_records_before_date,
    infer_tactical_overrides_from_ai_row,
    normalize_tactical_overrides,
    parse_inday_bias_state,
    parse_rail_geometry,
    solve_straight_traffic,
)


def _make_sample_runner(no: int, draw: int, style_pos: str, l400: str, win_odds: float, gear: str = "B"):
    hid = f"HK_TEST_{no}"
    card = {
        "場次": "1",
        "馬場欄位": 'HV (草地"C+3"賽道-向後移欄)',
        "途程": "1650",
        "班次": "第五班",
        "馬號": str(no),
        "horse_id": hid,
        "馬名": f"測試馬{no}",
        "原排檔": str(draw),
        "實質檔位": str(draw),
        "負磅": str(130 - no),
        "騎師": "潘頓" if no % 2 == 1 else "鍾易禮 (-2)",
        "配備": gear,
        "晨操14日快操": "4",
        "騎師親試": "是" if no <= 3 else "否",
        "同場同程戰績": "5(1-1-1-0-2)",
        "同程戰績": "6(1-1-1-0-3)",
        "獸醫摘要": "",
    }
    prof = {
        "horse_id": hid,
        "進口類別(PP/PPG)": "PP",
        "出生地/馬齡": "4歲",
        "現時評分": "35",
        "季初評分": "40",
        "好地戰績": "5(1-1-1-0-2)",
    }
    runs = [
        {
            "horse_id": hid,
            "場次": str(100 + no),
            "馬場跑道": '跑馬地草地"C+3"',
            "途程": "1650",
            "班次": "第五班",
            "掛牌": "好",
            "名次": str(min(10, no)),
            "實際負磅": str(128 - no),
            "沿途走位": style_pos,
            "完成時間": "1.40.20",
            "完賽秒數": "100.20",
            "末400秒數": l400,
            "餘勢加速差": "0.20" if no <= 3 else "0.55",
            "同場末400排名": str(no),
            "配備": gear,
            "競賽事件/備註": "無特別報告。",
        },
        {
            "horse_id": hid,
            "場次": str(50 + no),
            "馬場跑道": '跑馬地草地"B"',
            "途程": "1650",
            "班次": "第五班",
            "掛牌": "好",
            "名次": "04",
            "實際負磅": str(129 - no),
            "沿途走位": style_pos,
            "完成時間": "1.40.50",
            "完賽秒數": "100.50",
            "末400秒數": str(round(float(l400) + 0.35, 2)),
            "餘勢加速差": "0.35",
            "同場末400排名": "4",
            "配備": gear,
            "競賽事件/備註": "無特別報告。",
        },
    ]
    return hid, card, prof, runs, win_odds


class TestHkjcQuant2D(unittest.TestCase):
    def test_compute_last400_profile_normal_and_unraced(self):
        hid, card, prof, runs, _ = _make_sample_runner(1, 2, "4 4 4 2", "23.10", 5.0)
        res = compute_last400_profile(runs, [], card, prof, {}, "HV_TURF", 1650, "第五班", 23.5)
        self.assertEqual(res["sample_count"], 2)
        self.assertAlmostEqual(res["raw_avg_last400"], round((23.10 + 23.45) / 2, 2), places=2)
        self.assertAlmostEqual(res["avg_speed_kmh"], round((400.0 / 23.275) * 3.6, 1), places=1)
        self.assertGreaterEqual(res["last400_std"], 0.18)
        self.assertLessEqual(res["last400_std"], 0.55)

        # 慢步速修正驗證：完賽秒數明顯慢於標準時應加罰避免假快末段
        slow_runs = [dict(runs[0], 完賽秒數="103.00")]
        std_lookup = {("HV_TURF", 1650, "第五班"): {"std_sec": 100.0, "std_400": 23.5}}
        slow_res = compute_last400_profile(slow_runs, [], card, prof, std_lookup, "HV_TURF", 1650, "第五班", 23.5)
        fast_runs = [dict(runs[0], 完賽秒數="100.00")]
        fast_res = compute_last400_profile(fast_runs, [], card, prof, std_lookup, "HV_TURF", 1650, "第五班", 23.5)
        self.assertGreater(slow_res["norm_avg_last400"], fast_res["norm_avg_last400"])

        # 初出馬安全退回
        unraced = compute_last400_profile([], [], card, prof, {}, "HV_TURF", 1650, "第五班", 23.5)
        self.assertEqual(unraced["sample_count"], 0)
        self.assertAlmostEqual(unraced["last400_std"], 0.45, places=2)

    def test_build_2d_grid_mutual_exclusion_and_wide_detection(self):
        geom = parse_rail_geometry('HV (草地"C"賽道-向後移欄)', "", 1200)
        runners_state = [
            {"hno": "1", "draw": 1, "style": "領放", "avg_early_pos": 1.2, "avg_turn_pos": 1.2, "slow_gate_freq": 0.0},
            {"hno": "2", "draw": 2, "style": "跟前", "avg_early_pos": 1.8, "avg_turn_pos": 1.8, "slow_gate_freq": 0.0},
            {"hno": "3", "draw": 9, "style": "跟前", "avg_early_pos": 2.0, "avg_turn_pos": 2.0, "slow_gate_freq": 0.0},
            {"hno": "4", "draw": 2, "style": "後追", "avg_early_pos": 5.5, "avg_turn_pos": 5.5, "slow_gate_freq": 0.0},
            {"hno": "5", "draw": 7, "style": "居中", "avg_early_pos": 5.6, "avg_turn_pos": 5.6, "slow_gate_freq": 0.0},
        ]
        grid = build_2d_positional_grid(runners_state, geom, 1200, "NORMAL")
        slots = [(v["band_idx"], v["lane_slot"]) for v in grid.values()]
        self.assertEqual(len(slots), len(set(slots)), "2D grid slots must be mutually exclusive")
        # 3號外檔跟前且內側有2匹更快馬匹頂住，應被迫走外疊無遮擋
        self.assertTrue(grid["3"]["wide_no_cover"])
        self.assertGreaterEqual(grid["3"]["lane_400"], 3.0)

    def test_solve_straight_traffic_boxed_in_vs_clear(self):
        geom = parse_rail_geometry('HV (草地"C+3"賽道-向後移欄)', "", 1650)
        runners_by_hno = {
            "1": {"hno": "1", "draw": 1, "style": "領放", "slow_gate_freq": 0.0},
            "2": {"hno": "2", "draw": 2, "style": "居中", "slow_gate_freq": 0.0},
            "3": {"hno": "3", "draw": 6, "style": "跟前", "slow_gate_freq": 0.0},
        }
        grid_boxed = {
            "1": {"hno": "1", "p_idx": 0, "pos_400m": 0.0, "lane_400": 1.0, "horse_ahead_hno": None, "ahead_gap": None, "outer_blocker_hno": "3", "inner_blocked": True, "wide_no_cover": False, "outer_faster_cnt": 0},
            "2": {"hno": "2", "p_idx": 1, "pos_400m": 0.9, "lane_400": 1.0, "horse_ahead_hno": "1", "ahead_gap": 0.9, "outer_blocker_hno": "3", "inner_blocked": True, "wide_no_cover": False, "outer_faster_cnt": 1},
            "3": {"hno": "3", "p_idx": 2, "pos_400m": 1.1, "lane_400": 2.0, "horse_ahead_hno": None, "ahead_gap": None, "outer_blocker_hno": None, "inner_blocked": True, "wide_no_cover": False, "outer_faster_cnt": 0},
        }
        l400_map = {"1": 24.6, "2": 23.1, "3": 23.8}
        res_boxed = solve_straight_traffic(grid_boxed, l400_map, runners_by_hno, geom, 1650, "好地", False)
        self.assertTrue(res_boxed["2"]["is_boxed_in"])
        self.assertGreaterEqual(res_boxed["2"]["traffic_delay"], 0.17)

        grid_clear = {k: dict(v) for k, v in grid_boxed.items()}
        grid_clear["2"]["outer_blocker_hno"] = None
        res_clear = solve_straight_traffic(grid_clear, l400_map, runners_by_hno, geom, 1650, "好地", False)
        self.assertFalse(res_clear["2"]["is_boxed_in"])
        self.assertLessEqual(res_clear["2"]["traffic_delay"], 0.09)

    def test_extra_distance_tax_curve_vs_straight_and_worked_back(self):
        hv_wb = parse_rail_geometry('HV (草地"C"賽道-向後移欄)', "", 1650)
        hv_std = dict(hv_wb, worked_back=False)
        st_1000 = parse_rail_geometry('ST (草地"A"賽道)', "", 1000)

        m_hv, _ = compute_extra_distance_tax(3.0, 3.5, False, hv_wb, 1650, "好地", {}, 9)
        m_st1000, _ = compute_extra_distance_tax(6.5, 6.8, False, st_1000, 1000, "好地", {}, 12)
        self.assertGreater(m_hv, m_st1000)

        m_wb_cov, _ = compute_extra_distance_tax(3.0, 3.5, True, hv_wb, 1650, "好地", {}, 9)
        m_nowb_cov, _ = compute_extra_distance_tax(3.0, 3.5, True, hv_std, 1650, "好地", {}, 9)
        self.assertLess(m_wb_cov, m_nowb_cov)

    def test_analyze_race_quant_reproducible_schema_and_perf(self):
        styles = [
            "1 1 1 2", "2 2 2 3", "3 3 2 1", "4 4 3 4",
            "5 5 4 2", "6 6 5 5", "7 7 6 3", "8 8 7 6",
            "9 9 8 7", "10 10 9 8", "11 11 10 9", "12 12 11 10",
        ]
        draws = [1, 3, 2, 10, 6, 8, 12, 4, 5, 7, 9, 11]
        l400s = ["24.30", "23.80", "23.30", "23.70", "23.20", "23.60", "23.10", "23.90", "24.00", "24.10", "24.20", "24.50"]
        odds = [6.5, 9.0, 4.2, 14.0, 5.5, 11.0, 4.8, 18.0, 22.0, 28.0, 35.0, 45.0]

        r_cards, horse_map, runs_by_hid, trials_by_hid = [], {}, {}, {}
        win_pairs, qin_pairs, qpl_pairs = [], [], []
        for idx in range(12):
            no = idx + 1
            hid, card, prof, runs, w_odds = _make_sample_runner(no, draws[idx], styles[idx], l400s[idx], odds[idx])
            r_cards.append(card)
            horse_map[hid] = prof
            runs_by_hid[hid] = runs
            trials_by_hid[hid] = []
            win_pairs.append(f"{no}:{w_odds}")
        for a in range(1, 13):
            for b in range(a + 1, 13):
                qv = round(max(6.0, odds[a - 1] * odds[b - 1] * 0.45), 1)
                qin_pairs.append(f"{a}-{b}:{qv}")
                qpl_pairs.append(f"{a}-{b}:{round(max(2.5, qv * 0.36), 1)}")

        odds_row = {
            "獨贏賠率(WIN)": " | ".join(win_pairs),
            "位置賠率(PLA)": "",
            "連贏完整矩陣(QIN_ALL)": " | ".join(qin_pairs),
            "位置Q完整矩陣(QPL_ALL)": " | ".join(qpl_pairs),
            "熱門變動與落飛提示": "基準快照",
        }
        weather_row = {"草地掛牌": "好地", "直路風向風速": "西南偏南 風速6km/h (陣風8km/h)"}

        t0 = time.perf_counter()
        res1 = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")
        elapsed = time.perf_counter() - t0
        res2 = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")

        self.assertLess(elapsed, 0.5, f"12-runner 300x MC took too long: {elapsed:.3f}s")
        self.assertEqual(res1["q_col_str"], res2["q_col_str"])
        self.assertEqual(res1["r_col_str"], res2["r_col_str"])

        prob_sum = sum(x["ai_win_prob"] for x in res1["ranked_runners"])
        self.assertAlmostEqual(prob_sum, 100.0, delta=0.1)

        parsed_q = parse_win_prob_ranks(res1["q_col_str"])
        parsed_r = parse_gemini_sim_400m(res1["r_col_str"])
        self.assertEqual(len(parsed_q), 12)
        self.assertEqual(len(parsed_r), 12)
        for hno, q_info in parsed_q.items():
            self.assertEqual(q_info["ai_win_rank"], parsed_r[hno]["sim_rank"])

    def _build_fixture_field(self):
        styles = [
            "1 1 1 2", "2 2 2 3", "3 3 2 1", "4 4 3 4",
            "5 5 4 2", "6 6 5 5", "7 7 6 3", "8 8 7 6",
        ]
        draws = [1, 3, 2, 8, 6, 7, 4, 5]
        l400s = ["24.30", "23.80", "23.30", "23.70", "23.20", "23.60", "23.40", "23.90"]
        odds = [6.5, 9.0, 4.2, 14.0, 5.5, 11.0, 4.8, 18.0]
        r_cards, horse_map, runs_by_hid, trials_by_hid = [], {}, {}, {}
        win_pairs, qin_pairs, qpl_pairs = [], [], []
        for idx in range(8):
            no = idx + 1
            hid, card, prof, runs, w_odds = _make_sample_runner(no, draws[idx], styles[idx], l400s[idx], odds[idx])
            r_cards.append(card)
            horse_map[hid] = prof
            runs_by_hid[hid] = runs
            trials_by_hid[hid] = []
            win_pairs.append(f"{no}:{w_odds}")
        for a in range(1, 9):
            for b in range(a + 1, 9):
                qv = round(max(6.0, odds[a - 1] * odds[b - 1] * 0.45), 1)
                qin_pairs.append(f"{a}-{b}:{qv}")
                qpl_pairs.append(f"{a}-{b}:{round(max(2.5, qv * 0.36), 1)}")
        odds_row = {
            "獨贏賠率(WIN)": " | ".join(win_pairs),
            "位置賠率(PLA)": "",
            "連贏完整矩陣(QIN_ALL)": " | ".join(qin_pairs),
            "位置Q完整矩陣(QPL_ALL)": " | ".join(qpl_pairs),
            "熱門變動與落飛提示": "基準快照",
        }
        weather_row = {"草地掛牌": "好地", "直路風向風速": "西南偏南 風速6km/h (陣風8km/h)"}
        return r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row

    def test_tactical_overrides_recompute_pace_grid_and_mc(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        base = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")
        tac = {
            "pace_override": "FAST",
            "tactical_overrides": [
                {"no": 6, "early_shift": -3.0, "style_override": "領放", "pref_lane": 1, "finish_adj": -0.10, "note": "搶放:貼欄||試閘快"},
                {"no": 3, "early_shift": 2.0, "style_override": "居中", "pref_lane": 3, "finish_adj": 0.08, "note": "留後望空"},
            ],
        }
        ov1 = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23", tactical_overrides=tac)
        ov2 = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23", tactical_overrides=tac)

        self.assertEqual(ov1["pace_regime"], "FAST")
        self.assertIn("已套用AI戰術修正", ov1["mc_summary"]["tactical_feedback"])
        self.assertEqual(ov1["q_col_str"], ov2["q_col_str"])
        self.assertEqual(ov1["r_col_str"], ov2["r_col_str"])
        self.assertAlmostEqual(sum(x["ai_win_prob"] for x in ov1["ranked_runners"]), 100.0, delta=0.1)

        base_6 = next(x for x in base["ranked_runners"] if x["hno"] == "6")
        ov_6 = next(x for x in ov1["ranked_runners"] if x["hno"] == "6")
        self.assertLess(ov_6["pos_400m"], base_6["pos_400m"])
        self.assertEqual(ov_6["lane_400"], 1.0)
        self.assertNotIn(":", ov_6["tactic"])
        self.assertNotIn("||", ov_6["tactic"])

        parsed_q = parse_win_prob_ranks(ov1["q_col_str"])
        parsed_r = parse_gemini_sim_400m(ov1["r_col_str"])
        self.assertEqual(len(parsed_q), 8)
        self.assertEqual(len(parsed_r), 8)

    def test_extract_tactical_feedback_and_assemble_18col_row(self):
        norm_dict = normalize_tactical_overrides({
            "pace_override": "偏快步速",
            "tactical_overrides": {"6": {"early_shift": -9.0, "pref_lane": 9, "finish_adj": -1.0, "note": "極端限幅:測試||OK"}},
        })
        self.assertEqual(norm_dict["pace_override"], "FAST")
        self.assertEqual(norm_dict["by_hno"]["6"]["early_shift"], -3.5)
        self.assertEqual(norm_dict["by_hno"]["6"]["pref_lane"], 4)
        self.assertEqual(norm_dict["by_hno"]["6"]["finish_adj"], -0.35)
        self.assertNotIn(":", norm_dict["by_hno"]["6"]["note"])
        self.assertNotIn("||", norm_dict["by_hno"]["6"]["note"])

        self.assertIsNone(extract_tactical_feedback({"status": "PASS"}))
        ai_json = {
            "status": "ACTION",
            "status_label": "建議出擊",
            "pace_override": "NORMAL",
            "tactical_overrides": [{"no": 6, "early_shift": -1.5, "pref_lane": 1, "note": "貼欄跟前"}],
            "core_horse_numbers": [3, 5, 7],
            "core_reasons": ["① 測試", "【單邊檔位自檢】ok"],
        }
        tac_fb = extract_tactical_feedback(ai_json)
        self.assertIsNotNone(tac_fb)

        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        q_res = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23", tactical_overrides=tac_fb)
        row_18 = assemble_18col_row(q_res, ai_json, odds_row, "2026-12-23 01:00", is_flagship_gemini=True)
        self.assertEqual(len(row_18), 18)
        self.assertIn("【Gemini旗艦鎖定】", row_18[8])
        pq = parse_win_prob_ranks(row_18[16])
        pr = parse_gemini_sim_400m(row_18[17])
        self.assertEqual(len(pq), 8)
        self.assertEqual(len(pr), 8)
        for hno, q_info in pq.items():
            self.assertEqual(q_info["ai_win_rank"], pr[hno]["sim_rank"])

    def test_infer_tactical_overrides_from_ai_row(self):
        self.assertIsNone(infer_tactical_overrides_from_ai_row({}))
        self.assertIsNone(infer_tactical_overrides_from_ai_row(None))

        r_cards = [{"途程": "1650", "馬場欄位": 'HV (草地"C+3"賽道-向後移欄)'}]
        a_row = {
            "步速預判標籤": "正常偏快步速",
            "判定標籤": "🟢 建議出擊 (Gemini旗艦)",
            "觸發劇本": "劇本2 【Gemini旗艦鎖定】",
            "最後400米走位推演": "6:0.0:1.0:1.2:23.8:1:0.0:貼欄 || 9:2.4:2.8:3.4:23.2:2:0.5:外疊",
        }
        inferred = infer_tactical_overrides_from_ai_row(a_row, r_cards)
        self.assertIsNotNone(inferred)
        self.assertEqual(inferred["pace_override"], "FAST")
        self.assertEqual(inferred["tactical_overrides"], [])

    def test_mc_calibration_and_lone_speed_bonus(self):
        # 單騎領放局：1號領放，其餘7匹全數居中/後追
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        for idx in range(1, 8):
            hid = r_cards[idx]["horse_id"]
            for run in runs_by_hid[hid]:
                run["沿途走位"] = f"{idx + 4} {idx + 4} {idx + 4} {idx + 2}"
        # 1號固定領放
        for run in runs_by_hid[r_cards[0]["horse_id"]]:
            run["沿途走位"] = "1 1 1 2"
        res_lone = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")
        self.assertTrue(res_lone["lone_speed_mode"])
        leader_lone = next(x for x in res_lone["ranked_runners"] if x["hno"] == "1")
        # 單騎領放不應被壓到 0.0%，且單匹最高勝率應受合理收斂（<= 60%）
        self.assertGreater(leader_lone["trip_sim"]["mc_win_pct"], 0.0)
        self.assertLessEqual(max(x["trip_sim"]["mc_win_pct"] for x in res_lone["ranked_runners"]), 60.0)

        # 多前領互燒局對比：將 2,3,4 號也改為領放
        for idx in (1, 2, 3):
            for run in runs_by_hid[r_cards[idx]["horse_id"]]:
                run["沿途走位"] = "1 1 1 2"
        res_multi = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")
        self.assertFalse(res_multi["lone_speed_mode"])
        leader_multi = next(x for x in res_multi["ranked_runners"] if x["hno"] == "1")
        self.assertGreater(leader_lone["trip_sim"]["mc_win_pct"], leader_multi["trip_sim"]["mc_win_pct"])

    def test_strict_pass_gates_class5_boxed_and_hot_pair(self):
        def _fake(hno, rank, prob, odds, boxed=10.0, clean=80.0, mc_q=20.0, pos=1.0, steamer=False):
            return {
                "hno": str(hno),
                "ai_rank": rank,
                "ai_win_prob": prob,
                "win_odds": odds,
                "pos_400m": pos,
                "is_steamer": steamer,
                "highlights": [],
                "card": {"馬名": f"馬{hno}"},
                "trip_sim": {"boxed_in_pct": boxed, "clean_trip_pct": clean, "mc_top2_pct": mc_q},
            }

        # Gate A: 全班次（含第五班）均允許 ACTION 3 馬複式互串，冷門高賠不設上限；僅於勝率不足或過熱短飛時退守 MICRO/PASS
        r_c5 = [_fake(1, 1, 16.0, 6.0), _fake(2, 2, 15.0, 7.0), _fake(3, 3, 13.0, 8.0), _fake(4, 4, 11.0, 9.0)]
        qin_ok = {"1-2": 14.0, "1-3": 18.0, "2-3": 22.0}
        res_c5 = evaluate_pool_betting(r_c5[:3], r_c5, qin_ok, {}, 0, {}, race_class="第五班")
        self.assertEqual(res_c5["status"], "ACTION")
        # 勝率偏低 (<35%) 時即便是高賠亦不硬打 3 注，退守 PASS
        r_c5_low = [_fake(1, 1, 12.0, 8.0), _fake(2, 2, 11.0, 9.0), _fake(3, 3, 10.0, 11.0), _fake(4, 4, 9.0, 12.0)]
        res_c5_pass = evaluate_pool_betting(r_c5_low[:3], r_c5_low, qin_ok, {}, 0, {}, race_class="第五班")
        self.assertEqual(res_c5_pass["status"], "PASS")

        # Uncapped high-odds ACTION：即使核心含兩匹 >30 倍具支持理據冷門（3 注均價 120 倍），絕不因高賠率放棄
        r_bomb = [
            _fake(1, 1, 18.0, 28.0, mc_q=18.0, steamer=True),
            _fake(2, 2, 15.0, 45.0, mc_q=14.0, steamer=True),
            _fake(3, 3, 12.0, 68.0, mc_q=11.0),
            _fake(4, 4, 9.0, 4.0),
        ]
        qin_bomb = {"1-2": 80.0, "1-3": 120.0, "2-3": 160.0}
        res_bomb = evaluate_pool_betting(r_bomb[:3], r_bomb, qin_bomb, {}, 0, {}, race_class="第五班")
        self.assertEqual(res_bomb["status"], "ACTION")

        # Uncapped high-odds MICRO：僅有單條高賠 Q (120x) / PQ (45x) / WIN (35x) 亦照常出擊 MICRO
        r_micro_bomb = [
            _fake(1, 1, 15.0, 35.0, mc_q=16.0, steamer=True),
            _fake(2, 2, 12.0, 55.0, mc_q=12.0, steamer=True),
            _fake(3, 3, 10.0, 75.0, mc_q=6.0),
            _fake(4, 4, 9.0, 4.5),
        ]
        res_micro_bomb = evaluate_pool_betting(
            r_micro_bomb[:3], r_micro_bomb, {"1-2": 120.0, "1-3": 150.0, "2-3": 200.0}, {"1-2": 45.0}, 0, {}, race_class="第四班"
        )
        self.assertEqual(res_micro_bomb["status"], "MICRO")

        # Gate B: 核心膽塞車率 >= 50% (非領放 pos>0.5) 且缺望空配腳 → PASS
        r_box = [_fake(1, 1, 20.0, 4.0, boxed=55.0, clean=40.0, pos=1.8), _fake(2, 2, 15.0, 6.5, clean=50.0), _fake(3, 3, 13.0, 8.5, clean=55.0), _fake(4, 4, 10.0, 10.0)]
        res_box = evaluate_pool_betting(r_box[:3], r_box, qin_ok, {}, 0, {}, race_class="第三班")
        self.assertEqual(res_box["status"], "PASS")
        self.assertIn("塞車", res_box["status_label"])

        # Gate C: 核心雙熱 Q < 5.0 倍且第三選無 MC/落飛支撐 → PASS（只防過熱短飛）
        r_hot = [_fake(1, 1, 24.0, 3.0), _fake(2, 2, 20.0, 3.6), _fake(3, 3, 11.0, 12.0, mc_q=6.0, steamer=False), _fake(4, 4, 9.0, 14.0)]
        qin_hot = {"1-2": 4.8, "1-3": 18.0, "2-3": 22.0}
        res_hot = evaluate_pool_betting(r_hot[:3], r_hot, qin_hot, {}, 0, {}, race_class="第三班")
        self.assertEqual(res_hot["status"], "PASS")
        self.assertIn("過熱", res_hot["status_label"])

    def test_red_bias_cap_protects_strong_outer_runner(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 讓 4 號 (8檔外檔) 有最強末段＋落飛
        for run in runs_by_hid[r_cards[3]["horse_id"]]:
            run["末400秒數"] = "22.60"
            run["餘勢加速差"] = "0.10"
        odds_row["熱門變動與落飛提示"] = "🔥累積落飛:4號(開盤18.0→14.0, -22%)"
        pm_rows = [{
            "賽日": "2026/12/23",
            "場次": "R1-R3",
            "實測黃金跑線": "貼欄內檔1-2疊",
            "實測步速傾向": "前領佔優",
            "劇本3覆蓋": "【置信度：🔴】｜強實測覆蓋內欄",
        }]
        res = analyze_race_quant(4, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, pm_rows, "2026/12/23")
        r4 = next(x for x in res["ranked_runners"] if x["hno"] == "4")
        self.assertGreater(r4["trip_sim"]["mc_top2_pct"], 0.0)
        self.assertTrue(any("豁免覆盤封殺" in h for h in r4["highlights"]))

    def test_sim_physics_breakdown_and_realistic_margins(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        q_res = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/23")
        for x in q_res["ranked_runners"]:
            ts = x["trip_sim"]
            for k in (
                "raw_best_last400",
                "pace_adj_sec",
                "nominal_extra_dist_sec",
                "nominal_traffic_delay",
                "adj_last400",
                "style",
            ):
                self.assertIn(k, ts, f"trip_sim missing {k}")
            self.assertLessEqual(ts["raw_best_last400"], ts["avg_last400"])

        ai_json = {
            "status": "ACTION",
            "status_label": "建議出擊",
            "core_horse_numbers": [3, 5, 7],
            "win_ranking": [
                {"no": 3, "prob": 30.0},
                {"no": 5, "prob": 22.0},
                {"no": 7, "prob": 15.0},
                {"no": 1, "prob": 10.0},
                {"no": 2, "prob": 8.0},
                {"no": 6, "prob": 6.0},
                {"no": 4, "prob": 5.0},
                {"no": 8, "prob": 4.0},
            ],
            "core_reasons": ["① 測試", "【單邊檔位自檢】ok"],
        }
        row_18 = assemble_18col_row(q_res, ai_json, odds_row, "2026-12-25 11:00", is_flagship_gemini=True)
        pq = parse_win_prob_ranks(row_18[16])
        pr = parse_gemini_sim_400m(row_18[17])
        ordered = sorted(pr.values(), key=lambda s: s["sim_rank"])
        self.assertEqual(ordered[0]["margin_lengths"], 0.0)
        gaps = [round(ordered[i]["margin_lengths"] - ordered[i - 1]["margin_lengths"], 2) for i in range(1, len(ordered))]
        self.assertTrue(all(g > 0 for g in gaps), f"Margins must strictly increase: {gaps}")
        self.assertGreater(len(set(gaps)), 1, f"Margins should not be fixed equidistant 0.55L steps: {gaps}")
        for hno, q_info in pq.items():
            self.assertEqual(q_info["ai_win_rank"], pr[hno]["sim_rank"])

    def test_empirical_standards_short_going_and_numeric_class(self):
        all_runs = [
            {"名次": "01", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "82.10", "末400秒數": "22.80"},
            {"名次": "02", "掛牌": "好/快", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "81.90", "末400秒數": "22.70"},
            {"名次": "03", "掛牌": "好", "馬場跑道": '沙田草地"B"', "途程": "1400", "班次": "第三班", "完賽秒數": "82.30", "末400秒數": "22.90"},
            # 濕黏地必須排除
            {"名次": "01", "掛牌": "好/黏", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "85.50", "末400秒數": "25.00"},
        ]
        lookup = compute_empirical_standards([], all_runs)
        key = ("ST_TURF", 1400, "第三班")
        self.assertIn(key, lookup)
        self.assertAlmostEqual(lookup[key]["std_sec"], 82.10, places=2)
        self.assertAlmostEqual(lookup[key]["std_400"], 22.80, places=2)

    def test_unraced_longshot_cannot_override_raced_favorite(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 設 1 號為 1.4 倍實戰大熱，設 8 號為 35 倍初出零往績馬（有2課試閘+親試）
        runs_by_hid[r_cards[7]["horse_id"]] = []
        r_cards[7]["騎師親試"] = "是"
        trials_by_hid[r_cards[7]["horse_id"]] = [{"場地與跑道": "沙田草地"}, {"場地與跑道": "沙田草地"}]
        odds_row["獨贏賠率(WIN)"] = "1:1.4 | 2:8.0 | 3:9.0 | 4:14.0 | 5:12.0 | 6:15.0 | 7:10.0 | 8:35.0"
        res = analyze_race_quant(11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        fav = next(x for x in res["ranked_runners"] if x["hno"] == "1")
        deb = next(x for x in res["ranked_runners"] if x["hno"] == "8")
        # _build_fixture_field 中 #1 原末400最慢(24.30s)，取消有往績馬雙重市場收斂後，純物理 MC 仍壓制 #8(<15%)，
        # 而單次市場融合後最終勝率 ai_win_prob 由 1.4x 實戰大熱壓倒性領先 35.0x 初出冷馬
        self.assertGreater(fav["ai_win_prob"], deb["ai_win_prob"])
        self.assertLess(deb["ai_win_prob"], 10.0)
        self.assertLess(deb["trip_sim"]["mc_win_pct"], 15.0)
        self.assertNotIn("8號", res["pool_eval"]["bet_combo"])

    def test_dossier_reads_odds_capture_time(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        odds_row["擷取時間(HKT)"] = "2026-12-26 12:30"
        q_res = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        dossier = build_race_dossier_dict(q_res, weather_row, odds_row)
        self.assertEqual(dossier["賠率更新時間"], "2026-12-26 12:30")

    def test_scraper_date_lock_prevents_afternoon_jump_to_tomorrow(self):
        import ast
        import re as _re
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        from pathlib import Path

        src = Path("scraper.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_node = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "resolve_active_meeting_date"
        )
        ns = {"re": _re, "datetime": _dt, "HKT": _tz(_td(hours=8))}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "scraper.py", "exec"), ns)
        resolve_fn = ns["resolve_active_meeting_date"]

        hkt = _tz(_td(hours=8))
        afternoon_1226 = _dt(2026, 12, 26, 14, 45, tzinfo=hkt)
        # 即使 HKJC 頁面第一個連結跳去 2026/12/27，只要頁面或 Sheets 顯示今日有賽，23:30 前強制鎖定今日
        html_both = '<a href="?racedate=2026/12/27">明日</a><a href="?racedate=2026/12/26">今日</a>'
        self.assertEqual(resolve_fn(html_both, now_hkt=afternoon_1226), "2026/12/26")

        html_only_tmr = '<a href="?racedate=2026/12/27">明日</a>'
        self.assertEqual(
            resolve_fn(html_only_tmr, now_hkt=afternoon_1226, sheet_today_info=("ST", 11)),
            "2026/12/26",
        )
        # 23:35 HKT（當日完賽後）才允許自動切換到明日
        late_night = _dt(2026, 12, 26, 23, 35, tzinfo=hkt)
        self.assertEqual(
            resolve_fn(html_only_tmr, now_hkt=late_night, sheet_today_info=("ST", 11)),
            "2026/12/27",
        )
        # 海外轉播賽干擾（12/27 14:17 HKT）：S1 連結雖排在最前，仍須鎖定本地 HV 12/29
        noon_1227 = _dt(2026, 12, 27, 14, 17, tzinfo=hkt)
        html_simulcast = (
            '<a href="?racedate=2026/12/27&Racecourse=S1&RaceNo=1">有馬S1</a>'
            '<a href="?racedate=2026/12/29&Racecourse=HV&RaceNo=1">跑馬地</a>'
        )
        self.assertEqual(resolve_fn(html_simulcast, now_hkt=noon_1227), "2026/12/29")

        # 過期本地連結干擾（12/28 01:03 HKT）：排除過去賽日，選最近未來本地賽日 2026/12/29
        early_1228 = _dt(2026, 12, 28, 1, 3, tzinfo=hkt)
        html_past_and_future = (
            '<a href="?racedate=2026/12/27&Racecourse=HV&RaceNo=1">舊</a>'
            '<a href="?racedate=2027/01/01&Racecourse=ST&RaceNo=1">沙田元旦</a>'
            '<a href="?racedate=2026/12/29&Racecourse=HV&RaceNo=1">跑馬地明晚</a>'
        )
        self.assertEqual(resolve_fn(html_past_and_future, now_hkt=early_1228), "2026/12/29")

    def test_stumble_excuse_and_sha_tin_wide_traffic_calibration(self):
        from hkjc_quant import classify_running_style_and_incidents, solve_straight_traffic

        gear_dummy = {"speed_catalyst": False, "relax_catalyst": False, "tt_catalyst": False, "note": ""}
        runs = [{
            "場次": "229",
            "途程": "1200",
            "名次": "05",
            "沿途走位": "7 6 5",
            "競賽事件/備註": "出閘笨拙，其後不久嚴重失蹄，失去平衡及失地。",
        }]
        st_info = classify_running_style_and_incidents(runs, gear_dummy, 1400)
        self.assertTrue(st_info["excused_recent"])

        # 同樣前車較慢 0.28s 場景：跑馬地窄彎判塞車，沙田 30.5m 闊 A 欄不誤判死牆塞車
        grid = {
            "1": {"lane_400": 1.0, "pos_400m": 2.0, "p_idx": 3, "horse_ahead_hno": "2", "ahead_gap": 1.1,
                  "outer_blocker_hno": "3", "inner_blocked": True, "outer_faster_cnt": 1, "wide_no_cover": False},
            "2": {"lane_400": 1.0, "pos_400m": 0.9, "p_idx": 1, "horse_ahead_hno": None, "ahead_gap": None,
                  "outer_blocker_hno": None, "inner_blocked": True, "outer_faster_cnt": 0, "wide_no_cover": False},
        }
        l400 = {"1": 22.72, "2": 23.00}
        rb = {
            "1": {"draw": 3, "style": "居中", "slow_gate_freq": 0.0},
            "2": {"draw": 1, "style": "領放", "slow_gate_freq": 0.0},
        }
        hv_tr = solve_straight_traffic(grid, l400, rb, {"venue_type": "HV_TURF", "width_m": 22.8}, 1200, "好地", False)
        st_tr = solve_straight_traffic(grid, l400, rb, {"venue_type": "ST_TURF", "width_m": 30.5}, 1200, "好地", False)
        self.assertTrue(hv_tr["1"]["is_boxed_in"])
        self.assertFalse(st_tr["1"]["is_boxed_in"])
        self.assertLess(st_tr["1"]["traffic_delay"], hv_tr["1"]["traffic_delay"])

    def test_sha_tin_breezy_wind_and_class_step_up_suppresses_lone_speed(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 設為沙田 A 欄 1400m 第三班＋清勁西南風 19km/h（模擬 2026/12/26 實況）
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        weather_row["直路風向風速"] = "西南 風速19km/h (陣風22km/h)"
        # 設 1 號為升班單騎領放馬（四班升三班，末段慢），設 2 號為全場最快均末後追馬
        runs_by_hid[r_cards[0]["horse_id"]][0]["班次"] = "第四班"
        runs_by_hid[r_cards[0]["horse_id"]][0]["沿途走位"] = "1 1 1 1"
        runs_by_hid[r_cards[0]["horse_id"]][0]["末400秒數"] = "24.20"
        for rr in runs_by_hid[r_cards[1]["horse_id"]]:
            rr["沿途走位"] = "7 7 6 2"
            rr["末400秒數"] = "22.25"

        res = analyze_race_quant(9, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        leader = next(x for x in res["ranked_runners"] if x["hno"] == "1")
        closer = next(x for x in res["ranked_runners"] if x["hno"] == "2")
        self.assertGreaterEqual(leader["trip_sim"]["pace_adj_sec"], 0.0)
        self.assertLess(leader["trip_sim"]["mc_top2_pct"], 55.0)
        self.assertTrue(any("硬核末段Top2" in h for h in closer["highlights"]))

    def test_class5_hunts_high_odds_micro_and_blocks_3unit_action(self):
        from hkjc_quant import evaluate_pool_betting

        fake_ranked = [
            {"hno": "1", "card": {"馬名": "甲"}, "ai_rank": 1, "ai_win_prob": 30.0, "win_odds": 3.5, "pos_400m": 1.0,
             "is_steamer": True, "is_drifter": False, "trip_sim": {"boxed_in_pct": 5.0, "clean_trip_pct": 90.0, "mc_top2_pct": 45.0}},
            {"hno": "2", "card": {"馬名": "乙"}, "ai_rank": 2, "ai_win_prob": 22.0, "win_odds": 5.0, "pos_400m": 2.0,
             "is_steamer": False, "is_drifter": False, "trip_sim": {"boxed_in_pct": 10.0, "clean_trip_pct": 85.0, "mc_top2_pct": 35.0}},
            {"hno": "3", "card": {"馬名": "丙"}, "ai_rank": 3, "ai_win_prob": 15.0, "win_odds": 9.0, "pos_400m": 3.0,
             "is_steamer": False, "is_drifter": False, "trip_sim": {"boxed_in_pct": 12.0, "clean_trip_pct": 80.0, "mc_top2_pct": 22.0}},
            {"hno": "4", "card": {"馬名": "丁"}, "ai_rank": 4, "ai_win_prob": 8.0, "win_odds": 18.0, "pos_400m": 4.0,
             "is_steamer": False, "is_drifter": False, "trip_sim": {"boxed_in_pct": 15.0, "clean_trip_pct": 75.0, "mc_top2_pct": 10.0}},
        ]
        pe = evaluate_pool_betting(
            fake_ranked[:3],
            fake_ranked,
            {"1-2": 9.0, "1-3": 18.0, "2-3": 26.0},
            {"1-2": 3.5, "1-3": 6.5, "2-3": 8.5},
            debutant_cnt=0,
            bias_state={"confidence": "⚪"},
            race_class="第五班",
        )
        self.assertEqual(pe["status"], "ACTION")
        self.assertIn("3馬複式互串", pe["bet_combo"])
        # 若第五班核心雙熱過熱 (<5.0x) 但有高賠腳，仍應避開過熱短飛改轉 MICRO
        pe_hot_pair = evaluate_pool_betting(
            fake_ranked[:3],
            fake_ranked,
            {"1-2": 4.2, "1-3": 18.0, "2-3": 26.0},
            {"1-2": 2.0, "1-3": 6.5, "2-3": 8.5},
            debutant_cnt=0,
            bias_state={"confidence": "⚪"},
            race_class="第五班",
        )
        self.assertEqual(pe_hot_pair["status"], "MICRO")
        self.assertNotIn("1號甲 - 2號乙", pe_hot_pair["bet_combo"])

    def test_sha_tin_long_run_outer_draw_tucks_in_no_100pct_wide_illusion(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 設 #2 為 10 檔跟前馬，並確保內側有至少 2 匹領放/跟前快馬 (#1, #3, #7)
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        r_cards[1]["原排檔"] = "10"
        r_cards[1]["實質檔位"] = "10"
        for rr in runs_by_hid[r_cards[0]["horse_id"]]:
            rr["沿途走位"] = "1 1 1 2"
        for rr in runs_by_hid[r_cards[2]["horse_id"]]:
            rr["沿途走位"] = "2 2 2 1"
        for rr in runs_by_hid[r_cards[6]["horse_id"]]:
            rr["沿途走位"] = "2 3 3 2"
        for rr in runs_by_hid[r_cards[1]["horse_id"]]:
            rr["沿途走位"] = "3 3 2 2"

        st_res = analyze_race_quant(11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        st_h2 = next(x for x in st_res["ranked_runners"] if x["hno"] == "2")
        self.assertLess(st_h2["trip_sim"]["wide_trip_pct"], 65.0)

        # 驗證名義網格仍然互斥
        geom_st = parse_rail_geometry('ST (草地"A"賽道)', "", 1400)
        rs_list = [
            {"hno": x["hno"], "draw": x["draw"], "style": x["style"]["style"],
             "avg_early_pos": x["style"]["avg_early_pos"], "avg_turn_pos": x["style"]["avg_turn_pos"],
             "slow_gate_freq": x["style"]["slow_gate_freq"]}
            for x in st_res["ranked_runners"]
        ]
        nom_grid = build_2d_positional_grid(rs_list, geom_st, 1400, st_res["pace_regime"])
        slots = [(v["band_idx"], v["lane_slot"]) for v in nom_grid.values()]
        self.assertEqual(len(slots), len(set(slots)), "ST 1400m nominal 2D grid must stay mutually exclusive")

        # 對比跑馬地 C 欄 1200m 急彎：同配置外檔跟前馬應維持明顯較高之外疊率
        for c in r_cards:
            c["馬場欄位"] = 'HV (草地"C"賽道)'
            c["途程"] = "1200"
        hv_res = analyze_race_quant(11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        hv_h2 = next(x for x in hv_res["ranked_runners"] if x["hno"] == "2")
        self.assertGreater(hv_h2["trip_sim"]["wide_trip_pct"], st_h2["trip_sim"]["wide_trip_pct"])

    def test_protest_demoted_incident_gets_strong_excuse_boost(self):
        from hkjc_quant import classify_running_style_and_incidents

        gear_dummy = {"speed_catalyst": False, "relax_catalyst": False, "tt_catalyst": False, "note": ""}
        runs = [{
            "場次": "257",
            "途程": "1400",
            "名次": "02",
            "沿途走位": "4 4 3 2",
            "競賽事件/備註": "「星月飛雲」(K363) 因抗議成立而被貶為亞軍",
        }]
        info = classify_running_style_and_incidents(runs, gear_dummy, 1400)
        self.assertTrue(info["protest_demoted"])
        self.assertTrue(info["excused_recent"])
        self.assertIn("抗議被貶", info["excuse_note"])

        # 同條件兩匹馬：#1 抗議被貶 vs #2 正常亞軍，#1 應獲得更強末段修正 (-0.14s)
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        for c in (r_cards[0], r_cards[1]):
            c["負磅"] = "125"
            c["騎師"] = "潘頓"
            c["騎師親試"] = "是"
        r_cards[0]["原排檔"] = "5"
        r_cards[0]["實質檔位"] = "5"
        r_cards[1]["原排檔"] = "6"
        r_cards[1]["實質檔位"] = "6"
        for hid in (r_cards[0]["horse_id"], r_cards[1]["horse_id"]):
            runs_by_hid[hid] = [
                {
                    "horse_id": hid, "場次": "257", "馬場跑道": '沙田草地"A"', "途程": "1400",
                    "班次": "第三班", "掛牌": "好", "名次": "02", "實際負磅": "125",
                    "沿途走位": "4 4 3 2", "完成時間": "1.22.25", "完賽秒數": "82.25",
                    "末400秒數": "23.20", "餘勢加速差": "0.35", "同場末400排名": "3",
                    "配備": "B", "競賽事件/備註": "無特別報告。",
                }
            ]
        runs_by_hid[r_cards[0]["horse_id"]][0]["競賽事件/備註"] = "「星月飛雲」(K363) 因抗議成立而被貶為亞軍"
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        odds_row["獨贏賠率(WIN)"] = "1:7.0 | 2:7.0 | 3:5.0 | 4:10.0 | 5:6.0 | 6:12.0 | 7:8.0 | 8:18.0"

        res = analyze_race_quant(11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        h1 = next(x for x in res["ranked_runners"] if x["hno"] == "1")
        h2 = next(x for x in res["ranked_runners"] if x["hno"] == "2")
        self.assertTrue(any("抗議被貶" in hl for hl in h1["highlights"]))
        self.assertFalse(any("抗議被貶" in hl for hl in h2["highlights"]))
        self.assertLess(h1["adj_last400"], h2["adj_last400"])
        self.assertAlmostEqual(h2["adj_last400"] - h1["adj_last400"], 0.14, delta=0.02)

    def test_tiered_steamer_bonus_caps_longshot_noise(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 令 #1, #2, #3 條件盡量相同，僅賠率分別為 6.8x, 16.0x, 27.0x 且全數標示落飛
        for idx in (0, 1, 2):
            c = r_cards[idx]
            c["負磅"] = "125"
            c["騎師"] = "潘頓"
            c["騎師親試"] = "是"
            c["原排檔"] = str(idx + 3)
            c["實質檔位"] = str(idx + 3)
            hid = c["horse_id"]
            runs_by_hid[hid] = [
                {
                    "horse_id": hid, "場次": "200", "馬場跑道": '沙田草地"A"', "途程": "1400",
                    "班次": "第三班", "掛牌": "好", "名次": "04", "實際負磅": "125",
                    "沿途走位": "5 5 5 4", "完成時間": "1.22.50", "完賽秒數": "82.50",
                    "末400秒數": "23.20", "餘勢加速差": "0.40", "同場末400排名": "4",
                    "配備": "B", "競賽事件/備註": "無特別報告。",
                }
            ]
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        odds_row["獨贏賠率(WIN)"] = "1:6.8 | 2:16.0 | 3:27.0 | 4:5.0 | 5:8.0 | 6:10.0 | 7:12.0 | 8:20.0"
        odds_row["熱門變動與落飛提示"] = (
            "🔥累積落飛:1號(開盤14.0→6.8, -51%) | "
            "🔥累積落飛:2號(開盤40.0→16.0, -60%) | "
            "🔥累積落飛:3號(開盤54.0→27.0, -50%)"
        )

        res = analyze_race_quant(11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        h1 = next(x for x in res["ranked_runners"] if x["hno"] == "1")
        h2 = next(x for x in res["ranked_runners"] if x["hno"] == "2")
        h3 = next(x for x in res["ranked_runners"] if x["hno"] == "3")
        h8 = next(x for x in res["ranked_runners"] if x["hno"] == "8")
        self.assertTrue(any("臨場真錢落飛支持" in hl for hl in h1["highlights"]))
        self.assertTrue(any("冷門落飛支持" in hl for hl in h2["highlights"]))
        # 27x 冷門大落飛亦獲得冷門落飛支持（不設賠率上限放棄）
        self.assertTrue(any("冷門落飛支持" in hl for hl in h3["highlights"]))
        self.assertLess(h1["adj_last400"], h2["adj_last400"])
        self.assertLess(h3["adj_last400"], h8["adj_last400"])

    def test_flagship_inferred_overrides_do_not_lock_sha_tin_wide_trip(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        r_cards[1]["原排檔"] = "10"
        r_cards[1]["實質檔位"] = "10"
        for rr in runs_by_hid[r_cards[0]["horse_id"]]:
            rr["沿途走位"] = "1 1 1 2"
        for rr in runs_by_hid[r_cards[2]["horse_id"]]:
            rr["沿途走位"] = "2 2 2 1"
        for rr in runs_by_hid[r_cards[6]["horse_id"]]:
            rr["沿途走位"] = "2 3 3 2"
        for rr in runs_by_hid[r_cards[1]["horse_id"]]:
            rr["沿途走位"] = "3 3 2 2"

        # 模擬舊版已寫入 Google Sheets R 欄的旗艦鎖定列（#2 曾被記成 lane_400=3.0）
        a_row = {
            "步速預判標籤": "正常步速",
            "判定標籤": "🟢 建議出擊 (Gemini旗艦)",
            "觸發劇本": "劇本2 【Gemini旗艦鎖定】",
            "最後400米走位推演": "1:0.0:1.0:1.2:23.5:1:0.0:貼欄 || 2:1.5:3.0:3.2:23.2:2:0.5:外疊",
        }
        inferred = infer_tactical_overrides_from_ai_row(a_row, r_cards)
        self.assertIsNotNone(inferred)
        self.assertEqual(inferred["tactical_overrides"], [])
        res = analyze_race_quant(
            11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26",
            tactical_overrides=inferred,
        )
        h2 = next(x for x in res["ranked_runners"] if x["hno"] == "2")
        self.assertLess(h2["trip_sim"]["wide_trip_pct"], 65.0)

    def test_parse_inday_bias_state_neutral_pace_and_inside_red_accuracy(self):
        # 1) 步速公平括號內含「前領」與「後追」兩詞時，不可誤判為利前領或利後追
        for conf_tag in ("⚪", "🔴"):
            row_neutral = {
                "賽日": "2026/12/26",
                "場次": "全日R1-R11總結",
                "馬場/移欄": 'ST (草地"A"賽道)',
                "實測黃金跑線": "跑道發揮均衡（已完成11場轉彎冠軍平均5.2檔）",
                "實測步速傾向": "步速公平視臨場快慢（前領贏4場／居中後追贏7場）",
                "劇本3覆蓋": f"【置信度：{conf_tag}】｜維持觀察",
            }
            st = parse_inday_bias_state([row_neutral], "2026/12/26", 99)
            self.assertFalse(st["favor_front"])
            self.assertFalse(st["favor_closer"])
            self.assertFalse(st["favor_outer"])
            self.assertFalse(st["favor_inside"])

        # 2) 明確偏利中後追
        row_closer = {
            "賽日": "2026/12/26",
            "場次": "R1-R5",
            "馬場/移欄": 'ST (草地"A"賽道)',
            "實測黃金跑線": "跑道發揮均衡（已完成5場轉彎冠軍平均5.0檔）",
            "實測步速傾向": "利有遮擋中後追衝刺（7/11場頭馬留居6位或以後反勝）",
            "劇本3覆蓋": "【置信度：🟡】｜鬆綁觀察",
        }
        st_c = parse_inday_bias_state([row_closer], "2026/12/26", 6)
        self.assertFalse(st_c["favor_front"])
        self.assertTrue(st_c["favor_closer"])

        # 3) 內欄 🔴 覆盤（ov 內含「外檔豁免」字眼不可反轉成 favor_outer）
        row_inside = {
            "賽日": "2026/12/26",
            "場次": "R1-R3",
            "馬場/移欄": 'ST (草地"A"賽道)',
            "實測黃金跑線": "貼欄1-2疊黃金省位帶（頭3場轉彎冠軍平均1.67檔，內檔主導）",
            "實測步速傾向": "步速公平視臨場快慢（前領贏1場／居中後追贏2場）",
            "劇本3覆蓋": "【置信度：🔴】｜強化內欄省位帶權重（保留高MC/落飛外檔豁免）",
        }
        st_in = parse_inday_bias_state([row_inside], "2026/12/26", 4, venue_type="ST_TURF")
        self.assertTrue(st_in["active"])
        self.assertTrue(st_in["favor_inside"])
        self.assertFalse(st_in["favor_outer"])
        self.assertFalse(st_in["favor_front"])
        self.assertFalse(st_in["favor_closer"])

    def test_mixed_track_postmortem_isolates_turf_awt_and_st1000(self):
        target_date = "2026/12/26"
        today_cards = []
        all_runs = []

        def _add_race(
            rno: int,
            course: str,
            dist: int,
            win_draw: int,
            runnerup_draw: int,
            field_size: int = 10,
            skip_winner: bool = False,
        ):
            for hno in range(1, field_size + 1):
                bno = f"T{rno:02d}{hno}"
                draw = win_draw if hno == 1 else (runnerup_draw if hno == 2 else (hno if hno not in (win_draw, runnerup_draw) else min(14, 10 + hno % 4)))
                today_cards.append({
                    "賽日": target_date,
                    "場次": str(rno),
                    "馬場欄位": course,
                    "途程": str(dist),
                    "烙號": bno,
                    "馬號": str(hno),
                    "實質檔位": str(draw),
                })
                if skip_winner and hno == 1:
                    continue
                all_runs.append({
                    "日期": target_date,
                    "烙號": bno,
                    "馬名": f"馬{rno}_{hno}",
                    "名次": f"{hno:02d}",
                    "檔位": str(draw),
                    "沿途走位": "5 5 4 1" if hno == 1 else f"{min(14, hno + 2)} {min(14, hno + 2)} {hno}",
                })

        # R1-R3 草地 1400m：內檔主導 (1, 2, 2)，各 10 匹
        _add_race(1, 'ST (草地"A"賽道)', 1400, 1, 2)
        _add_race(2, 'ST (草地"A"賽道)', 1400, 2, 3)
        _add_race(3, 'ST (草地"A"賽道)', 1400, 2, 1)
        # R4 草地 1000m 直路：14檔贏（必須被剔除於轉彎統計之外）
        _add_race(4, 'ST (草地"A"賽道)', 1000, 14, 12)
        # R5-R6 全天候泥地 1200m：外檔佔優 (11, 12)
        _add_race(5, "ST (全天候跑道)", 1200, 11, 9)
        _add_race(6, "ST (全天候跑道)", 1200, 12, 10)
        # R9 少於 10 駒（7 匹）草地賽：7檔勝，不應拉高轉彎平均檔位
        _add_race(9, 'ST (草地"A"賽道)', 1600, 7, 6, field_size=7)
        # R10 缺頭馬殘缺賽果（缺 pos=1）：不可把亞軍當冠軍納入統計
        _add_race(10, 'ST (草地"A"賽道)', 1400, 13, 12, skip_winner=True)

        weather_row = {"草地掛牌": "好地", "泥地掛牌": "好地", "直路風向風速": "西南 風速10km/h"}
        pm = analyze_inday_postmortem_quant(target_date, today_cards, all_runs, {}, weather_row)
        self.assertIsNotNone(pm)
        # R10 缺頭馬必須被略過，R9 少於 10 駒必須剔除於轉彎統計之外
        self.assertNotIn(10, pm["done_rnos"])
        self.assertEqual(pm["turf_stats"]["n_small_field"], 1)
        self.assertEqual(pm["turf_stats"]["n_turn"], 3)
        # 3 場草地轉彎賽內檔主導 -> 🟡；2 場泥地未滿 3 場門檻 -> 維持 ⚪ neutral
        self.assertEqual(pm["turf_stats"]["direction"], "inside")
        self.assertEqual(pm["turf_stats"]["conf"], "🟡")
        self.assertLessEqual(pm["turf_stats"]["avg_win_draw"], 2.0)
        self.assertEqual(pm["turf_stats"]["n_st1000"], 1)
        self.assertEqual(pm["awt_stats"]["direction"], "neutral")
        self.assertEqual(pm["awt_stats"]["conf"], "⚪")

        row_cols = pm["sheet_row_8col"]
        pm_row_dict = {
            "賽日": row_cols[0],
            "場次": row_cols[1],
            "馬場/移欄": row_cols[2],
            "掛牌": row_cols[3],
            "實測黃金跑線": row_cols[4],
            "實測步速傾向": row_cols[5],
            "劇本3覆蓋": row_cols[6],
            "投注與失誤覆盤": row_cols[7],
        }
        st_turf = parse_inday_bias_state([pm_row_dict], target_date, 11, venue_type="ST_TURF")
        self.assertTrue(st_turf["active"])
        self.assertEqual(st_turf["confidence"], "🟡")
        self.assertTrue(st_turf["favor_inside"])
        self.assertFalse(st_turf["favor_outer"])

        st_awt = parse_inday_bias_state([pm_row_dict], target_date, 11, venue_type="ST_AWT")
        self.assertFalse(st_awt["active"])
        self.assertFalse(st_awt["favor_outer"])
        self.assertFalse(st_awt["favor_inside"])

        # 再補第 3 場泥地 (R7: 10/9檔) 與第 4 場草地 (R8: 2/1檔) -> 泥地升 🟡 outer、草地升 🔴 inside
        _add_race(7, "ST (全天候跑道)", 1200, 10, 9)
        _add_race(8, 'ST (草地"A"賽道)', 1400, 2, 1)
        pm2 = analyze_inday_postmortem_quant(target_date, today_cards, all_runs, {}, weather_row)
        self.assertIsNotNone(pm2)
        self.assertEqual(pm2["turf_stats"]["direction"], "inside")
        self.assertEqual(pm2["turf_stats"]["conf"], "🔴")
        self.assertEqual(pm2["awt_stats"]["direction"], "outer")
        self.assertEqual(pm2["awt_stats"]["conf"], "🟡")

        row_cols2 = pm2["sheet_row_8col"]
        pm_row_dict2 = {
            "賽日": row_cols2[0],
            "場次": row_cols2[1],
            "馬場/移欄": row_cols2[2],
            "掛牌": row_cols2[3],
            "實測黃金跑線": row_cols2[4],
            "實測步速傾向": row_cols2[5],
            "劇本3覆蓋": row_cols2[6],
            "投注與失誤覆盤": row_cols2[7],
        }
        st_turf2 = parse_inday_bias_state([pm_row_dict2], target_date, 11, venue_type="ST_TURF")
        self.assertTrue(st_turf2["active"])
        self.assertEqual(st_turf2["confidence"], "🔴")
        self.assertTrue(st_turf2["favor_inside"])
        self.assertFalse(st_turf2["favor_outer"])

        st_awt2 = parse_inday_bias_state([pm_row_dict2], target_date, 11, venue_type="ST_AWT")
        self.assertTrue(st_awt2["active"])
        self.assertEqual(st_awt2["confidence"], "🟡")
        self.assertTrue(st_awt2["favor_outer"])
        self.assertFalse(st_awt2["favor_inside"])

        # 純草地覆盤不可套用到泥地
        turf_only_row = {
            "賽日": target_date,
            "場次": "R1-R3",
            "馬場/移欄": 'ST (草地"A"賽道)',
            "實測黃金跑線": "中外疊望空衝刺帶（頭3場轉彎冠軍平均8.0檔）",
            "實測步速傾向": "偏利前領/跟前（3/3場頭馬早段守前3位）",
            "劇本3覆蓋": "【置信度：🔴】｜啟動劇本3實測覆蓋：大幅鬆綁外檔扣分",
        }
        st_awt_blocked = parse_inday_bias_state([turf_only_row], target_date, 4, venue_type="ST_AWT")
        self.assertFalse(st_awt_blocked["active"])
        self.assertFalse(st_awt_blocked["favor_inside"])
        self.assertFalse(st_awt_blocked["favor_outer"])

    def test_date_leakage_guard_filters_same_day_and_future_runs_and_trials(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        hid1 = r_cards[0]["horse_id"]
        runs_by_hid[hid1] = [
            {
                "horse_id": hid1, "日期": "2026/12/10", "場次": "200", "馬場跑道": '跑馬地草地"C+3"',
                "途程": "1650", "班次": "第五班", "掛牌": "好", "名次": "04", "實際負磅": "128",
                "沿途走位": "4 4 4 4", "完成時間": "1.40.80", "完賽秒數": "100.80",
                "末400秒數": "23.80", "餘勢加速差": "0.35", "同場末400排名": "4",
                "配備": "B", "競賽事件/備註": "無特別報告。",
            },
            {
                "horse_id": hid1, "日期": "2026/12/26", "場次": "260", "馬場跑道": '跑馬地草地"C+3"',
                "途程": "1650", "班次": "第五班", "掛牌": "好", "名次": "01", "實際負磅": "115",
                "沿途走位": "1 1 1 1", "完成時間": "1.38.50", "完賽秒數": "98.50",
                "末400秒數": "21.80", "餘勢加速差": "0.10", "同場末400排名": "1",
                "配備": "B", "競賽事件/備註": "無特別報告。",
            },
            {
                "horse_id": hid1, "日期": "2026/12/29", "場次": "270", "馬場跑道": '跑馬地草地"C+3"',
                "途程": "1650", "班次": "第五班", "掛牌": "好", "名次": "01", "實際負磅": "116",
                "沿途走位": "1 1 1 1", "完成時間": "1.38.40", "完賽秒數": "98.40",
                "末400秒數": "21.70", "餘勢加速差": "0.10", "同場末400排名": "1",
                "配備": "B", "競賽事件/備註": "無特別報告。",
            },
        ]
        trials_by_hid[hid1] = [
            {"horse_id": hid1, "試閘日期": "2026/12/01", "場地與跑道": "沙田草地"},
            {"horse_id": hid1, "試閘日期": "2026/12/26", "場地與跑道": "沙田草地"},
        ]
        res = analyze_race_quant(
            1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26"
        )
        h1 = next(x for x in res["ranked_runners"] if x["hno"] == "1")
        self.assertEqual(h1["trip_sim"]["sample_count"], 1)
        self.assertAlmostEqual(h1["trip_sim"]["avg_last400"], 23.80, places=2)
        self.assertEqual(h1["wt"]["last_actual_weight"], 128)
        self.assertEqual([t["試閘日期"] for t in h1["trials"]], ["2026/12/01"])

        std_runs = [
            {"日期": "2026/12/01", "名次": "01", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "82.10", "末400秒數": "22.80"},
            {"日期": "2026/12/05", "名次": "01", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "82.20", "末400秒數": "22.90"},
            {"日期": "2026/12/10", "名次": "02", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "82.30", "末400秒數": "23.00"},
            # 當日與未來賽果（不應計入標準）
            {"日期": "2026/12/26", "名次": "01", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "78.00", "末400秒數": "20.80"},
            {"日期": "2026/12/29", "名次": "01", "掛牌": "好", "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "3", "完賽秒數": "77.50", "末400秒數": "20.70"},
        ]
        self.assertEqual(len(filter_records_before_date(std_runs, "2026/12/26", ("日期",))), 3)
        std_lookup = compute_empirical_standards([], std_runs, before_date="2026/12/26")
        self.assertAlmostEqual(std_lookup[("ST_TURF", 1400, "第三班")]["std_sec"], 82.20, places=2)
        self.assertAlmostEqual(std_lookup[("ST_TURF", 1400, "第三班")]["std_400"], 22.90, places=2)

    def test_mc_incorporates_live_inday_track_bias(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        for c in r_cards:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        # 設 #4 (8檔) 為後追馬，#1 (1檔) 為領放馬
        for rr in runs_by_hid[r_cards[3]["horse_id"]]:
            rr["沿途走位"] = "8 8 8 3"
        for rr in runs_by_hid[r_cards[0]["horse_id"]]:
            rr["沿途走位"] = "1 1 1 2"

        base = analyze_race_quant(
            5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26"
        )
        pm_outer_closer = [{
            "賽日": "2026/12/26",
            "場次": "R1-R4",
            "馬場/移欄": 'ST (草地"A"賽道)',
            "實測黃金跑線": "中外疊望空衝刺帶（頭4場轉彎冠軍平均8.2檔）",
            "實測步速傾向": "利有遮擋中後追衝刺（3/4場頭馬留居6位或以後反勝）",
            "劇本3覆蓋": "【置信度：🔴】｜啟動劇本3實測覆蓋：大幅鬆綁外檔扣分並調升中外疊跑線契合馬權重",
        }]
        biased = analyze_race_quant(
            5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, pm_outer_closer, "2026/12/26"
        )
        base_h4 = next(x for x in base["ranked_runners"] if x["hno"] == "4")
        bias_h4 = next(x for x in biased["ranked_runners"] if x["hno"] == "4")
        self.assertGreater(
            bias_h4["trip_sim"]["mc_win_pct"] + bias_h4["trip_sim"]["mc_top2_pct"],
            base_h4["trip_sim"]["mc_win_pct"] + base_h4["trip_sim"]["mc_top2_pct"],
        )

    def test_debutant_adj_last400_aligned_between_mc_and_softmax_and_no_double_shrinkage(self):
        # 1) 初出 35x 冷馬 #8 的 adj_last400 必須與 base_adj_map 市場先驗錨定一致（>= raced_med + 0.15）
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        runs_by_hid[r_cards[7]["horse_id"]] = []
        r_cards[7]["騎師親試"] = "是"
        trials_by_hid[r_cards[7]["horse_id"]] = [{"場地與跑道": "沙田草地"}, {"場地與跑道": "沙田草地"}]
        odds_row["獨贏賠率(WIN)"] = "1:2.0 | 2:7.0 | 3:9.0 | 4:14.0 | 5:12.0 | 6:15.0 | 7:10.0 | 8:35.0"
        res_deb = analyze_race_quant(
            11, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26"
        )
        raced_l400s = sorted(x["adj_last400"] for x in res_deb["ranked_runners"] if x["trip_sim"]["sample_count"] > 0)
        raced_med = raced_l400s[len(raced_l400s) // 2]
        deb8 = next(x for x in res_deb["ranked_runners"] if x["hno"] == "8")
        self.assertGreaterEqual(deb8["adj_last400"], raced_med + 0.15)

        # 2) 兩匹基本面完全相同的有往績馬（#1 3.0x vs #2 25.0x），其純物理 adj_last400 必須一致（無雙重市場收斂）
        r_cards2, horse_map2, runs_by_hid2, trials_by_hid2, weather_row2, odds_row2 = self._build_fixture_field()
        for idx in (0, 1):
            c = r_cards2[idx]
            c["負磅"] = "125"
            c["騎師"] = "潘頓"
            c["騎師親試"] = "是"
            c["原排檔"] = str(idx + 3)
            c["實質檔位"] = str(idx + 3)
            hid = c["horse_id"]
            runs_by_hid2[hid] = [
                {
                    "horse_id": hid, "場次": "200", "馬場跑道": '沙田草地"A"', "途程": "1400",
                    "班次": "第三班", "掛牌": "好", "名次": "04", "實際負磅": "125",
                    "沿途走位": "5 5 5 4", "完成時間": "1.22.50", "完賽秒數": "82.50",
                    "末400秒數": "23.20", "餘勢加速差": "0.40", "同場末400排名": "4",
                    "配備": "B", "競賽事件/備註": "無特別報告。",
                }
            ]
        for c in r_cards2:
            c["馬場欄位"] = 'ST (草地"A"賽道)'
            c["途程"] = "1400"
            c["班次"] = "第三班"
        odds_row2["獨贏賠率(WIN)"] = "1:3.0 | 2:25.0 | 3:6.0 | 4:8.0 | 5:10.0 | 6:12.0 | 7:14.0 | 8:20.0"
        res_eq = analyze_race_quant(
            11, r_cards2, horse_map2, runs_by_hid2, trials_by_hid2, {}, weather_row2, odds_row2, [], "2026/12/26"
        )
        eq1 = next(x for x in res_eq["ranked_runners"] if x["hno"] == "1")
        eq2 = next(x for x in res_eq["ranked_runners"] if x["hno"] == "2")
        self.assertAlmostEqual(eq1["adj_last400"], eq2["adj_last400"], places=2)
        # 融合後 #1 (3.0x) 的最終勝率仍應顯著高於 #2 (25.0x)
        self.assertGreater(eq1["ai_win_prob"], eq2["ai_win_prob"])

    def test_p2_openrouter_prompt_synced_and_hkt_defined_before_parse(self):
        from pathlib import Path
        import cloud_ai_analyst as caa

        dt = caa._parse_hkt_dt("2026-12-26 12:30")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.utcoffset().total_seconds(), 8 * 3600)

        src = Path("cloud_ai_analyst.py").read_text(encoding="utf-8")
        self.assertLess(src.index("HKT = timezone(timedelta(hours=8))"), src.index("def _parse_hkt_dt"))
        self.assertIn("全班次（含第五班）不設冷門賠率上限", src)
        self.assertIn("逾 25 分鐘", src)
        self.assertNotIn("逾 45 分鐘", src)

    def test_p2_resolve_postrace_target_dates_handles_delayed_backfill(self):
        import ast
        import re as _re
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        from pathlib import Path

        src = Path("scraper.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_node = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "resolve_postrace_target_dates"
        )
        ns = {"re": _re, "datetime": _dt, "timedelta": _td}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "scraper.py", "exec"), ns)
        fn = ns["resolve_postrace_target_dates"]

        hkt = _tz(_td(hours=8))
        # 1) 顯式 RACE_DATE 優先
        self.assertEqual(
            fn({"2026/12/20": {"A": "1"}, "2026/12/26": {"B": "2"}}, "2026/12/26", _dt(2026, 12, 27, 10, 0, tzinfo=hkt), explicit_race_date="2026-12-20"),
            ["2026/12/20"],
        )
        # 2) 常規昨日賽日
        self.assertEqual(
            fn({"2026/12/26": {"A": "1"}}, "2026/12/30", _dt(2026, 12, 27, 2, 0, tzinfo=hkt)),
            ["2026/12/26"],
        )
        # 3) 延遲 3 天補跑（偵測賽日已跳到 2027/01/01）
        horses = {"2026/12/26": {"A": "1"}, "2027/01/01": {"B": "2"}}
        now_1229 = _dt(2026, 12, 29, 12, 0, tzinfo=hkt)
        self.assertEqual(
            fn(horses, "2027/01/01", now_1229, archived_run_counts={"2026/12/26": 5}),
            ["2026/12/26"],
        )
        self.assertEqual(
            fn(horses, "2027/01/01", now_1229, archived_run_counts={"2026/12/26": 120}),
            [],
        )
        # 4) 超過 7 天的舊排位不再自動重抓
        self.assertEqual(
            fn({"2026/12/10": {"A": "1"}}, "2027/01/01", now_1229, archived_run_counts={}),
            [],
        )

    def test_p2_build_dashboard_resolve_target_date(self):
        self.assertEqual(resolve_dashboard_target_date(["2026/12/23", "2026/12/26"], "2026-12-23"), "2026/12/23")
        self.assertEqual(resolve_dashboard_target_date(["2026/12/23", "2026/12/26"], ""), "2026/12/26")
        self.assertEqual(resolve_dashboard_target_date(["2026/12/23", "2026/12/26"], "2026/12/01"), "2026/12/26")

    def test_bug1_official_race_result_independent_of_prerace_date_filter(self):
        import argparse
        import contextlib
        import io
        from unittest.mock import patch
        from scripts import cloud_dispatch

        r_cards = [
            {"馬號": "1", "horse_id": "H1", "馬名": "甲", "實質檔位": "3"},
            {"馬號": "2", "horse_id": "H2", "馬名": "乙", "實質檔位": "6"},
        ]
        today_runs = {
            "H1": [{"名次": "02", "檔位": "3", "獨贏賠率": "4.5", "沿途走位": "4 3 2", "完成時間": "1.22.10", "末400秒數": "22.80"}],
            "H2": [{"名次": "01", "檔位": "6", "獨贏賠率": "8.0", "沿途走位": "6 5 1", "完成時間": "1.21.95", "末400秒數": "22.40"}],
        }
        off_res = build_official_race_result(r_cards, today_runs)
        self.assertEqual([x["no"] for x in off_res], [2, 1])
        self.assertEqual(off_res[0]["pos"], 1)

        fake_payload = {
            "meta": {"race_date": "2026/12/26", "track_bias": None},
            "races": [{
                "race_no": 1,
                "course": 'ST (草地"A"賽道)',
                "distance": 1400,
                "race_class": "第三班",
                "status": "ACTION",
                "bet_combo": "1-2",
                "official_result": off_res,
                "runners": [{"no": 1, "name": "甲", "draw": 3, "gemini_brief": {"runs": []}}],
            }],
        }
        buf = io.StringIO()
        with patch.object(cloud_dispatch, "_fetch_dashboard_json", return_value=fake_payload):
            with contextlib.redirect_stdout(buf):
                cloud_dispatch.cmd_postmortem(argparse.Namespace())
        out = buf.getvalue()
        self.assertIn("1名:#2乙(6檔/W:8.0/走:6 5 1/22.40s)", out)
        self.assertIn("2名:#1甲(3檔/W:4.5/走:4 3 2/22.80s)", out)

    def test_bug2_intraday_flash_steamer_jilu_recognized(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        odds_row["熱門變動與落飛提示"] = "⚡臨場急落:2號(上輪10.0→7.5, -25%)"
        res = analyze_race_quant(
            5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26"
        )
        h2 = next(x for x in res["ranked_runners"] if x["hno"] == "2")
        self.assertTrue(h2["is_steamer"])
        self.assertTrue(any("臨場真錢落飛支持" in hl for hl in h2["highlights"]))

    def test_bug3_cloud_dispatch_dossier_prints_vet_note_from_runner(self):
        import argparse
        import contextlib
        import io
        from pathlib import Path
        from unittest.mock import patch
        from scripts import cloud_dispatch

        fake_payload = {
            "meta": {"race_date": "2026/12/26", "rail": "ST A", "going": "好地", "wind": "--", "weather_summary": "--"},
            "races": [{
                "race_no": 1,
                "course": 'ST (草地"A"賽道)',
                "distance": 1400,
                "race_class": "第三班",
                "std_final_400": 22.9,
                "top3_win": "1(3.0)",
                "steam_alert": "-",
                "qin_top": [],
                "qpl_top": [],
                "scratched_runners": [{"no": 3, "name": "退出馬", "draw": 3, "reason": "臨場賠率退出(SCR)"}],
                "runners": [{
                    "no": 1, "name": "測試馬", "draw": 1, "weight": 125, "jockey": "潘頓", "trainer": "蔡約翰",
                    "gear": "B", "win": 3.0, "pla": 1.4, "jockey_trial": "是",
                    "vet_note": "流鼻血",
                    "gemini_brief": {"weight_detail": "實負125磅", "rating_trend": "60", "records": "-", "runs": [], "trials": []},
                }],
            }],
        }
        buf = io.StringIO()
        with patch.object(cloud_dispatch, "_fetch_dashboard_json", return_value=fake_payload):
            with contextlib.redirect_stdout(buf):
                cloud_dispatch.cmd_dossier(argparse.Namespace(races="1"))
        out = buf.getvalue()
        self.assertIn("流鼻血", out)
        self.assertIn("SCRATCHED: #3退出馬", out)

        dash_src = Path("build_dashboard.py").read_text(encoding="utf-8")
        self.assertIn('"vet_summary": rc.get("獸醫摘要", "")', dash_src)

    def test_bug4_late_scratch_excluded_and_draws_shifted_inward(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        for idx, c in enumerate(r_cards, start=1):
            c["原排檔"] = str(idx)
            c["實質檔位"] = str(idx)

        # 移除 #2 (2檔) 的 WIN 賠率，模擬臨場退賽
        odds_row["獨贏賠率(WIN)"] = "1:4.0 | 3:5.0 | 4:6.0 | 5:7.0 | 6:8.0 | 7:10.0 | 8:14.0"
        res = analyze_race_quant(
            1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26"
        )
        self.assertEqual(len(res["ranked_runners"]), 7)
        self.assertNotIn("2", [x["hno"] for x in res["ranked_runners"]])
        self.assertEqual(res["scratched_runners"][0]["no"], 2)

        by_hno = {x["hno"]: x for x in res["ranked_runners"]}
        self.assertEqual(by_hno["1"]["draw"], 1)
        self.assertEqual(by_hno["3"]["draw"], 2)
        self.assertEqual(by_hno["8"]["draw"], 7)

        # 尚未開盤（盲測空 win_map）時不可誤殺任何馬匹
        active_blind, scr_blind = filter_active_runners_and_recalc_draws(r_cards, {})
        self.assertEqual(len(active_blind), 8)
        self.assertEqual(scr_blind, [])

    def test_bug5_postmortem_llm_cannot_overwrite_structured_surface_fields(self):
        pm_quant = {
            "sheet_row_8col": [
                "2026/12/26",
                "R1-R6",
                'ST (草地"A"賽道)',
                "草:好地｜泥:好地",
                "草地:貼欄1-2疊黃金省位帶（頭3場轉彎冠軍平均2.0檔）｜泥地:🟡初步外移至中外疊2-4疊（頭2場轉彎冠軍平均9.5檔）",
                "草地:步速公平視臨場快慢（前領贏1場／居中後追贏2場）｜泥地:偏利前領/跟前（2/2場頭馬早段守前3位）",
                "【置信度：🔴】｜【適用 R7-R11】｜啟動劇本3實測覆蓋：強化內欄省位帶權重｜泥地獨立不套用草地偏移",
                "預設覆盤評語",
            ]
        }
        pm_ai = {
            "golden_lane": "今天全部有利外檔",
            "pace_tendency": "全部利放頭",
            "override_summary": "改寫覆蓋",
            "bet_review": "R1-R6 實戰檢討：前領馬較預期搶眼。",
        }
        merged = merge_postmortem_llm_row(pm_quant, pm_ai)
        self.assertEqual(merged[4], pm_quant["sheet_row_8col"][4])
        self.assertEqual(merged[5], pm_quant["sheet_row_8col"][5])
        self.assertEqual(merged[6], pm_quant["sheet_row_8col"][6])
        self.assertEqual(merged[7], "R1-R6 實戰檢討：前領馬較預期搶眼。")

    def test_cloud_ai_analyst_batch_read_sheets_retries_429_and_creates_missing(self):
        class _FakeWS:
            def __init__(self, title):
                self.title = title
                self.updated = []

            def update(self, values, range_name):
                self.updated.append((range_name, values))

        class _FakeSS:
            def __init__(self):
                self.ws_calls = 0
                self.batch_calls = 0
                self.created = []
                self._sheets = [_FakeWS("當日排位與晨操")]

            def worksheets(self):
                self.ws_calls += 1
                return list(self._sheets)

            def add_worksheet(self, title, rows, cols):
                ws = _FakeWS(title)
                self.created.append(title)
                self._sheets.append(ws)
                return ws

            def values_batch_get(self, ranges):
                self.batch_calls += 1
                if self.batch_calls == 1:
                    raise RuntimeError("APIError: [429]: Quota exceeded")
                return {
                    "valueRanges": [
                        {"values": [["賽日", "場次", "馬號"], ["2026/12/26", "1", "1"]]},
                        {"values": [["ai_uid", "賽日"]]},
                    ]
                }

        fake_ss = _FakeSS()
        ws_map, data = batch_read_sheets(
            fake_ss,
            ["當日排位與晨操", "AI場次分析建議"],
            ensure_headers_map={"AI場次分析建議": ["ai_uid", "賽日"]},
            retry_wait_base=0.0,
        )
        self.assertEqual(fake_ss.ws_calls, 1)
        self.assertEqual(fake_ss.batch_calls, 2)
        self.assertEqual(fake_ss.created, ["AI場次分析建議"])
        self.assertEqual(len(data["當日排位與晨操"]), 1)
        self.assertEqual(data["當日排位與晨操"][0]["場次"], "1")
        self.assertEqual(data["AI場次分析建議"], [])
        self.assertIn("AI場次分析建議", ws_map)

    def test_backtest_engine_zero_leakage_calibration_and_roi(self):
        from scripts.backtest import evaluate_backtest_dataset, format_backtest_report

        r_cards_1, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        card_rows = []
        all_runs = []
        for idx, c in enumerate(r_cards_1):
            c_r1 = dict(c, 賽日="2026/12/26", 場次="1", 馬場欄位='ST (草地"A"賽道)', 途程="1400", 班次="第三班", 烙號=f"B1{idx:02d}")
            card_rows.append(c_r1)
            for rr in runs_by_hid[c["horse_id"]]:
                all_runs.append(dict(rr, 日期="2026/12/10", 烙號=f"B1{idx:02d}", 馬名=c["馬名"]))
            # 當日賽果（#3 勝、#5 第二、#7 第三）
            plc_map = {3: 1, 5: 2, 7: 3, 1: 4, 2: 5, 4: 6, 6: 7, 8: 8}
            plc = plc_map[int(c["馬號"])]
            all_runs.append({
                "horse_id": c["horse_id"], "烙號": f"B1{idx:02d}", "馬名": c["馬名"],
                "日期": "2026/12/26", "場次": "261", "名次": f"{plc:02d}",
                "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "第三班", "掛牌": "好",
                "檔位": c["實質檔位"], "獨贏賠率": str(4.2 if int(c["馬號"]) == 3 else 10.0),
                "沿途走位": "4 3 1" if plc == 1 else "5 5 5", "完賽秒數": "82.00", "末400秒數": "22.50",
            })
            # 未來賽果（不應洩漏到 2026/12/26 的模型運算）
            all_runs.append({
                "horse_id": c["horse_id"], "烙號": f"B1{idx:02d}", "馬名": c["馬名"],
                "日期": "2026/12/29", "場次": "291", "名次": "01",
                "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "第三班", "掛牌": "好",
                "檔位": c["實質檔位"], "獨贏賠率": "2.0", "沿途走位": "1 1 1", "完賽秒數": "79.00", "末400秒數": "21.10",
            })

        # 第二場：4 匹初出馬觸發黑盒 PASS，冷門 25.0x 贏出
        r_cards_2, hm2, rbh2, _, _, o2 = self._build_fixture_field()
        for idx, c in enumerate(r_cards_2):
            hid_new = f"HK_C5_{idx + 1}"
            horse_map[hid_new] = hm2[c["horse_id"]]
            c_r2 = dict(c, horse_id=hid_new, 賽日="2026/12/26", 場次="2", 馬場欄位='ST (草地"A"賽道)', 途程="1400", 班次="第五班", 烙號=f"B2{idx:02d}")
            card_rows.append(c_r2)
            if idx >= 4:
                for rr in rbh2[c["horse_id"]]:
                    all_runs.append(dict(rr, horse_id=hid_new, 日期="2026/12/08", 烙號=f"B2{idx:02d}", 馬名=c["馬名"]))
            plc = 1 if int(c["馬號"]) == 8 else (int(c["馬號"]) + 1)
            all_runs.append({
                "horse_id": hid_new, "烙號": f"B2{idx:02d}", "馬名": c["馬名"],
                "日期": "2026/12/26", "場次": "262", "名次": f"{plc:02d}",
                "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "第五班", "掛牌": "好",
                "檔位": c["實質檔位"], "獨贏賠率": str(25.0 if plc == 1 else 8.0),
                "沿途走位": "8 7 1" if plc == 1 else "3 3 4", "完賽秒數": "83.00", "末400秒數": "23.10",
            })

        all_sheets = {
            "當日排位與晨操": card_rows,
            "馬匹檔案": list(horse_map.values()),
            "歷季賽績庫": all_runs,
            "試閘明細庫": [],
            "跑道標準與紀錄時間": [],
            "天氣與跑道監測": [{**weather_row, "賽日": "2026/12/26", "擷取時間(HKT)": "2026-12-26 12:30"}],
            "賠率走勢與彩池快照": [
                {**odds_row, "odds_uid": "20261226_R1_LATEST", "賽日": "2026/12/26", "場次": "1", "擷取時間(HKT)": "2026-12-26 12:30"},
                {**o2, "odds_uid": "20261226_R2_LATEST", "賽日": "2026/12/26", "場次": "2", "擷取時間(HKT)": "2026-12-26 12:30"},
            ],
        }
        report = evaluate_backtest_dataset(all_sheets, dates=["2026/12/26"])
        self.assertEqual(report["summary"]["total_races"], 2)
        self.assertGreaterEqual(report["status_stats"]["PASS"]["races"], 1)
        self.assertGreater(report["summary"]["brier_score"], 0.0)
        self.assertLess(report["summary"]["brier_score"], 1.0)
        self.assertGreater(report["summary"]["market_brier_score"], 0.0)
        self.assertLess(report["summary"]["market_brier_score"], 1.0)
        self.assertEqual(
            sum(b["count"] for b in report["calibration"]),
            report["summary"]["total_runners"],
        )
        txt = format_backtest_report(report, verbose=True)
        self.assertIn("HKJC v6.4 無洩漏歷史回測報告", txt)
        self.assertIn("勝率校準區間", txt)
        self.assertIn("逐場明細", txt)

    def test_polish1_scraper_merge_closing_odds_preserves_qin_qpl(self):
        import ast
        from pathlib import Path

        src = Path("scraper.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_node = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "merge_closing_odds_row"
        )
        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "scraper.py", "exec"), ns)
        merge_fn = ns["merge_closing_odds_row"]

        prev_row = [
            "20261226_R1_LATEST", "2026/12/26", "1", "ST", "2026-12-26 12:28", "-2",
            "1:3.5 | 2:6.0", "1:1.5 | 2:2.0", "1號(3.5倍)", "🔥累積落飛:2號",
            "1-2:8.5", "1-2:8.5 | 1-3:12.0", "1-2:3.2", "1-2:3.2 | 1-3:4.5", "https://example.com",
        ]
        new_row = [
            "20261226_R1_LATEST", "2026/12/26", "1", "ST", "2026-12-26 12:58", "-32",
            "1:3.4 | 2:5.8", "1:1.5 | 2:1.9", "1號(3.4倍)", "",
            "", "", "", "", "https://example.com",
        ]
        merged = merge_fn(new_row, prev_row)
        self.assertEqual(merged[4], "2026-12-26 12:58")
        self.assertEqual(merged[6], "1:3.4 | 2:5.8")
        self.assertEqual(merged[9], "🔥累積落飛:2號")
        self.assertEqual(merged[10], "1-2:8.5")
        self.assertEqual(merged[11], "1-2:8.5 | 1-3:12.0")
        self.assertEqual(merged[12], "1-2:3.2")
        self.assertEqual(merged[13], "1-2:3.2 | 1-3:4.5")
        self.assertIn("preserve_nonempty=True", src[src.index("def capture_all_races_odds"):src.index("def scrape_course_standards_and_records")])

    def test_polish2_import_gemini_skips_phase1_openrouter(self):
        from pathlib import Path

        src = Path("cloud_ai_analyst.py").read_text(encoding="utf-8")
        self.assertLess(src.index("is_manual_import = bool(args.import_gemini or manual_raw)"), src.index("# Phase 1:"))
        self.assertIn("if pm_quant and not is_manual_import:", src)

    def test_polish3_cloud_dispatch_import_gemini_chunks_and_passes_date(self):
        import argparse
        import json
        import tempfile
        from unittest.mock import patch
        from scripts import cloud_dispatch

        big_payload = {
            "races": {
                "1": {"status": "PASS", "core_reasons": ["x" * 70]},
                "2": {"status": "PASS", "core_reasons": ["y" * 70]},
                "3": {"status": "PASS", "core_reasons": ["z" * 70]},
            }
        }
        chunks = cloud_dispatch._chunk_gemini_import_payloads(big_payload, max_bytes=220)
        self.assertGreaterEqual(len(chunks), 2)
        seen = set()
        for ch in chunks:
            self.assertLessEqual(len(ch.encode("utf-8")), 220)
            seen.update(json.loads(ch)["races"].keys())
        self.assertEqual(seen, {"1", "2", "3"})

        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as tf:
            json.dump({"races": {"1": {"status": "PASS"}}}, tf)
            tf.flush()
            with patch.object(cloud_dispatch, "_dispatch_and_optionally_wait") as mock_disp:
                cloud_dispatch.cmd_import_gemini(
                    argparse.Namespace(file=tf.name, date="2026/12/26", wait=True, timeout=180)
                )
            mock_disp.assert_called_once()
            sent_inputs = mock_disp.call_args.args[0]
            self.assertEqual(sent_inputs["run_mode"], "import_gemini")
            self.assertEqual(sent_inputs["race_date"], "2026/12/26")

    def test_polish4_index_html_has_official_result_and_scratched_banners(self):
        import shutil
        import subprocess
        from pathlib import Path

        html = Path("index.html").read_text(encoding="utf-8")
        for token in ("renderOfficialResultBanner", "renderScratchedBanner", "official_result", "scratched_runners"):
            self.assertIn(token, html)
        idx_fn = html.find("function getEffectiveRank(")
        idx_rows = html.find("function renderRunnerRowsHtml(")
        self.assertGreater(idx_fn, 0, "getEffectiveRank must be a top-level function")
        self.assertLess(idx_fn, idx_rows, "getEffectiveRank must be defined outside/before renderRunnerRowsHtml")
        self.assertNotIn("const getEffectiveRank =", html)

        if shutil.which("node"):
            js_test = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync('index.html', 'utf8');
const code = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)].map(m => m[1]).filter(s => s.trim()).join('\n;\n');
const noop = () => ({ innerHTML: '', textContent: '', style: {}, className: '', classList: { add(){}, remove(){}, toggle(){}, contains(){return false;} }, addEventListener(){}, querySelector(){return noop();}, querySelectorAll(){return [];}, getContext(){return new Proxy({}, { get: () => () => {} });}, getBoundingClientRect(){return {width:800,height:360};} });
const ctx = {
  console, document: { getElementById: noop, querySelector: noop, querySelectorAll: () => [], createElement: noop, addEventListener(){}, body: noop() },
  window: { devicePixelRatio: 1, innerWidth: 1280, addEventListener(){}, matchMedia: () => ({ matches: false, addEventListener(){} }) },
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: async () => ({ ok: false }),
  requestAnimationFrame: () => 0, cancelAnimationFrame(){}, setTimeout: () => 0, clearTimeout(){},
  Math, Date, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, parseFloat, parseInt, isFinite, isNaN,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const sampleRace = {
  race_no: 1, status: 'MICRO', bet_combo: '連贏Q 1號甲 - 2號乙 (實賠 9.0 倍)',
  runners: [
    { no: 1, name: '甲', draw: 1, ai_win_rank: 1, ai_win_prob: 25, role_tag: '主膽' },
    { no: 2, name: '乙', draw: 2, ai_win_rank: 2, ai_win_prob: 18, role_tag: '配腳' },
  ],
  official_result: [
    { pos: 1, no: 1, name: '甲', draw: 1, win_odds: '3.2' },
    { pos: 2, no: 2, name: '乙', draw: 2, win_odds: '5.5' },
  ],
  scratched_runners: [{ no: 3, name: '丙', draw: 3, reason: '退出' }],
};
const off = ctx.renderOfficialResultBanner(sampleRace);
const scr = ctx.renderScratchedBanner(sampleRace);
if (!off.includes('官方頭四名') || !off.includes('命中連贏 Q')) throw new Error('Bad official banner: ' + off);
if (!scr.includes('臨場退出')) throw new Error('Bad scratch banner: ' + scr);
"""
            res = subprocess.run(["node", "-e", js_test], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"Node smoke test failed: {res.stderr}\n{res.stdout}")

    def test_backtest_market_odds_str_key_and_workflow_wiring(self):
        from pathlib import Path
        from scripts.backtest import evaluate_backtest_dataset, format_backtest_report

        r_cards, horse_map, runs_by_hid, _, weather_row, _ = self._build_fixture_field()
        card_rows = []
        all_runs = []
        for idx, c in enumerate(r_cards):
            hno = int(c["馬號"])
            card_rows.append(dict(c, 賽日="2026/12/26", 場次="1", 馬場欄位='ST (草地"A"賽道)', 途程="1400", 班次="第三班", 烙號=f"M1{idx:02d}"))
            for rr in runs_by_hid[c["horse_id"]]:
                all_runs.append(dict(rr, 日期="2026/12/10", 烙號=f"M1{idx:02d}", 馬名=c["馬名"]))
            plc = 1 if hno == 3 else (2 if hno == 5 else hno + (1 if hno < 3 else 0))
            if hno == 4:
                plc = 4
            all_runs.append({
                "horse_id": c["horse_id"], "烙號": f"M1{idx:02d}", "馬名": c["馬名"],
                "日期": "2026/12/26", "場次": "301", "名次": f"{min(plc, 8):02d}",
                "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "第三班", "掛牌": "好",
                "檔位": c["實質檔位"], "獨贏賠率": "2.0" if hno == 3 else "20.0",
                "沿途走位": "2 2 1" if hno == 3 else "6 6 6", "完賽秒數": "82.00", "末400秒數": "22.40",
            })

        # 刻意設定 #3 獨贏 2.0 倍大熱贏出、其餘皆 20.0 倍；若仍誤用 int key，market_brier_score 會退化為 0.10938（均勻 1/8）
        odds_fav = {
            "odds_uid": "20261226_R1_LATEST",
            "賽日": "2026/12/26",
            "場次": "1",
            "擷取時間(HKT)": "2026-12-26 12:30",
            "獨贏賠率(WIN)": " | ".join(f"{h}:{'2.0' if h == 3 else '20.0'}" for h in range(1, 9)),
            "連贏完整矩陣(QIN_ALL)": "3-5:6.5",
            "位置Q完整矩陣(QPL_ALL)": "3-5:2.8",
        }
        sheets = {
            "當日排位與晨操": card_rows,
            "馬匹檔案": list(horse_map.values()),
            "歷季賽績庫": all_runs,
            "試閘明細庫": [],
            "跑道標準與紀錄時間": [],
            "天氣與跑道監測": [{**weather_row, "賽日": "2026/12/26", "擷取時間(HKT)": "2026-12-26 12:30"}],
            "賠率走勢與彩池快照": [odds_fav],
        }
        rep = evaluate_backtest_dataset(sheets, dates=["2026/12/26"])
        s = rep["summary"]
        self.assertEqual(s["mkt_races"], 1)
        self.assertEqual(s["model_brier_on_mkt"], s["brier_score"])
        # 均勻分布 8 匹馬的 Brier 為 (0.875^2 + 7*0.125^2)/8 = 0.109375；大熱 2.0x 贏出應遠低於此值
        self.assertLess(s["market_brier_score"], 0.06)

        txt = format_backtest_report(rep)
        self.assertIn("【班次分佈】", txt)
        self.assertIn("【逐日統計】", txt)
        self.assertIn("有賠率(1場)", txt)

        yml = Path(".github/workflows/hkjc_auto.yml").read_text(encoding="utf-8")
        self.assertIn("- backtest", yml)
        self.assertIn("scripts/backtest.py --dump-sheets /tmp/sheets_dump.json", yml)
        self.assertIn("steps.resolve_mode.outputs.mode != 'skip' && steps.resolve_mode.outputs.mode != 'backtest'", yml)

        disp = Path("scripts/cloud_dispatch.py").read_text(encoding="utf-8")
        self.assertIn('"backtest"', disp)

    def test_v641_calibrated_defaults_and_ablation_suite(self):
        from hkjc_quant import analyze_race_quant
        from scripts.backtest import ABLATION_PRESETS, format_ablation_table, run_ablation_suite

        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()

        # 1) quant_opts=None 與未傳參數完全一致；總勝率精確等於 100.0%
        base_a = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        base_b = analyze_race_quant(1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26", quant_opts=None)
        self.assertEqual(base_a["q_col_str"], base_b["q_col_str"])
        self.assertAlmostEqual(sum(x["ai_win_prob"] for x in base_a["ranked_runners"]), 100.0, places=1)

        # 2) 新預設 (0.42 / 0.45) 應比舊 v6.4 (0.34 / 0.55) 顯著收斂極端熱門自信度
        old_res = analyze_race_quant(
            1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26",
            quant_opts={"softmax_temp": 0.34, "phys_market_weight": 0.55},
        )
        new_explicit = analyze_race_quant(
            1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26",
            quant_opts={"softmax_temp": 0.42, "phys_market_weight": 0.45},
        )
        self.assertEqual(base_a["q_col_str"], new_explicit["q_col_str"])
        self.assertLessEqual(
            max(x["ai_win_prob"] for x in base_a["ranked_runners"]),
            max(x["ai_win_prob"] for x in old_res["ranked_runners"]),
        )

        # 3) bias_scale_map=0.0 生效：
        #    (a) HV_TURF + 🔴 favor_outer（fixture 中多駒 lane_fin >= 2.8）必觸發外疊修正，歸零後須與無覆盤完全一致
        hv_pm_outer = [{
            "賽日": "2026/12/26", "場次": "R1-R4", "馬場/移欄": 'HV (草地"C+3"賽道-向後移欄)', "掛牌": "好",
            "實測黃金跑線": "中外疊望空衝刺帶（頭4場轉彎冠軍平均8.0檔）",
            "實測步速傾向": "步速公平視臨場快慢（前領贏2場／居中後追贏2場）",
            "劇本3覆蓋": "【置信度：🔴】｜啟動劇本3實測覆蓋：大幅鬆綁外檔扣分",
            "投注與失誤覆盤": "外疊佔優",
        }]
        hv_no_bias = analyze_race_quant(5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        hv_full_bias = analyze_race_quant(5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, hv_pm_outer, "2026/12/26")
        hv_zero_scale = analyze_race_quant(
            5, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, hv_pm_outer, "2026/12/26",
            quant_opts={"bias_scale_map": {"HV_TURF": 0.0}},
        )
        self.assertEqual(hv_no_bias["q_col_str"], hv_zero_scale["q_col_str"])
        self.assertEqual(hv_no_bias["r_col_str"], hv_zero_scale["r_col_str"])
        self.assertTrue(hv_full_bias["bias_state"]["favor_outer"])
        self.assertNotEqual(hv_no_bias["r_col_str"], hv_full_bias["r_col_str"])

        #    (b) ST_TURF + 🔴 favor_inside（fixture 中內欄馬 lane_fin <= 2.2）歸零後亦須與無覆盤完全一致
        st_cards = [dict(c, 馬場欄位='ST (草地"A"賽道)', 途程="1400") for c in r_cards]
        st_pm_inside = [{
            "賽日": "2026/12/26", "場次": "R1-R4", "馬場/移欄": 'ST (草地"A"賽道)', "掛牌": "好",
            "實測黃金跑線": "貼欄1-2疊黃金省位帶（頭4場轉彎冠軍平均2.5檔，內檔主導）",
            "實測步速傾向": "步速公平視臨場快慢（前領贏2場／居中後追贏2場）",
            "劇本3覆蓋": "【置信度：🔴】｜啟動劇本3實測覆蓋：強化內欄省位帶權重",
            "投注與失誤覆盤": "內疊佔優",
        }]
        st_no_bias = analyze_race_quant(5, st_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/26")
        st_full_bias = analyze_race_quant(5, st_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, st_pm_inside, "2026/12/26")
        st_zero_scale = analyze_race_quant(
            5, st_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, st_pm_inside, "2026/12/26",
            quant_opts={"bias_scale_map": {"ST_TURF": 0.0}},
        )
        self.assertEqual(st_no_bias["q_col_str"], st_zero_scale["q_col_str"])
        self.assertEqual(st_no_bias["r_col_str"], st_zero_scale["r_col_str"])
        self.assertTrue(st_full_bias["bias_state"]["favor_inside"])
        self.assertNotEqual(st_no_bias["r_col_str"], st_full_bias["r_col_str"])

        # 直接核對 compute_extra_distance_tax 的 bias_scale 與收斂後外疊折讓（22% -> 0.78x）
        st_geom = parse_rail_geometry('ST (草地"A"賽道)', "", 1400)
        outer_bs = {"active": True, "favor_outer": True}
        m_base, s_base = compute_extra_distance_tax(3.0, 3.2, False, st_geom, 1400, "好地", {}, 9)
        m_zero, s_zero = compute_extra_distance_tax(3.0, 3.2, False, st_geom, 1400, "好地", outer_bs, 9, bias_scale=0.0)
        m_outer, _ = compute_extra_distance_tax(3.0, 3.2, False, st_geom, 1400, "好地", outer_bs, 9, bias_scale=1.0)
        self.assertEqual((m_base, s_base), (m_zero, s_zero))
        self.assertLess(m_outer, m_base)
        self.assertGreater(m_outer, m_base * 0.65)

        # 4) run_ablation_suite 正常跑完 4 組回歸對照並輸出表格
        card_rows = []
        all_runs = []
        for idx, c in enumerate(r_cards):
            hno = int(c["馬號"])
            card_rows.append(dict(c, 賽日="2026/12/26", 場次="1", 馬場欄位='ST (草地"A"賽道)', 途程="1400", 班次="第三班", 烙號=f"A1{idx:02d}"))
            for rr in runs_by_hid[c["horse_id"]]:
                all_runs.append(dict(rr, 日期="2026/12/10", 烙號=f"A1{idx:02d}", 馬名=c["馬名"]))
            plc = 1 if hno == 3 else (2 if hno == 5 else hno + (1 if hno < 3 else 0))
            if hno == 4:
                plc = 4
            all_runs.append({
                "horse_id": c["horse_id"], "烙號": f"A1{idx:02d}", "馬名": c["馬名"],
                "日期": "2026/12/26", "場次": "401", "名次": f"{min(plc, 8):02d}",
                "馬場跑道": '沙田草地"A"', "途程": "1400", "班次": "第三班", "掛牌": "好",
                "檔位": c["實質檔位"], "獨贏賠率": "3.5" if hno == 3 else "12.0",
                "沿途走位": "2 2 1" if hno == 3 else "6 6 6", "完賽秒數": "82.00", "末400秒數": "22.40",
            })
        sheets = {
            "當日排位與晨操": card_rows,
            "馬匹檔案": list(horse_map.values()),
            "歷季賽績庫": all_runs,
            "試閘明細庫": [],
            "跑道標準與紀錄時間": [],
            "天氣與跑道監測": [{**weather_row, "賽日": "2026/12/26", "擷取時間(HKT)": "2026-12-26 12:30"}],
            "賠率走勢與彩池快照": [{**odds_row, "odds_uid": "20261226_R1_LATEST", "賽日": "2026/12/26", "場次": "1", "擷取時間(HKT)": "2026-12-26 12:30"}],
        }
        ab_res = run_ablation_suite(sheets, dates=["2026/12/26"])
        self.assertEqual(len(ab_res), len(ABLATION_PRESETS))
        self.assertEqual(len(ab_res), 6)
        tbl = format_ablation_table(ab_res)
        self.assertIn("OLD_V64", tbl)
        self.assertIn("V641_BASE", tbl)
        self.assertIn("P0_BOTH", tbl)
        self.assertIn("ECE%", tbl)
        self.assertIn("Brier 最佳 2 組", tbl)

    def test_micro_pool_math_verifies_only_actual_bet_legs(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        odds_row = dict(odds_row)
        odds_row["獨贏賠率(WIN)"] = "1:2.8 | 2:6.3 | 3:9.2 | 4:15.0 | 5:18.0 | 6:20.0 | 7:25.0 | 8:30.0"
        odds_row["連贏完整矩陣(QIN_ALL)"] = "1-2:7.2 | 1-3:11.0 | 2-3:21.0 | 1-4:28.0"
        odds_row["位置Q完整矩陣(QPL_ALL)"] = "1-2:3.5 | 1-3:4.9 | 2-3:6.7"
        q_res = analyze_race_quant(
            2, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/29"
        )
        # 1) 雙注 Q 模式：絕不可把未下注的 1-2(7.2倍) 混入 pool_math
        ai_q = {
            "status": "MICRO",
            "status_label": "五班高賠狙擊 2注Q",
            "core_horse_numbers": [3, 2, 1],
            "bet_mode": "落飛核心拖雙對高賠連贏Q (小注2注)",
            "bet_combo": "連贏Q 1號焦點 - 3號有盈勇士 (實賠 11.0 倍) ＋ 連贏Q 2號銳高 - 3號有盈勇士 (實賠 21.0 倍)",
            "pool_math": "fallback",
        }
        row_q = assemble_18col_row(q_res, ai_q, odds_row, "2026-12-29 15:57 HKT", is_flagship_gemini=True)
        pool_math_q = row_q[11]
        self.assertIn("實際2注", pool_math_q)
        self.assertIn("1-3 Q(11.0倍)", pool_math_q)
        self.assertIn("2-3 Q(21.0倍)", pool_math_q)
        self.assertIn("均價 16.0 倍(最低 11.0 倍)", pool_math_q)
        self.assertNotIn("1-2", pool_math_q)
        self.assertNotIn("7.2", pool_math_q)

        # 2) 混合 獨贏W + 位置Q 模式
        ai_mix = {
            "status": "MICRO",
            "status_label": "半冷W＋位置PQ",
            "core_horse_numbers": [3, 2, 1],
            "bet_mode": "半冷單W ＋ 位置PQ (小注2注)",
            "bet_combo": "半冷獨贏 3號有盈勇士 (實賠 9.2 倍) ＋ 位置Q 2號銳高 - 3號有盈勇士 (實賠 6.7 倍)",
            "pool_math": "fallback",
        }
        row_mix = assemble_18col_row(q_res, ai_mix, odds_row, "2026-12-29 15:57 HKT", is_flagship_gemini=True)
        pool_math_mix = row_mix[11]
        self.assertIn("實際2注", pool_math_mix)
        self.assertIn("3號W(9.2倍)", pool_math_mix)
        self.assertIn("2-3 PQ(6.7倍)", pool_math_mix)
        self.assertIn("均價 7.9 倍(最低 6.7 倍)", pool_math_mix)
        self.assertNotIn("1-2", pool_math_mix)

    def test_tactical_override_note_does_not_duplicate_draw_prefix(self):
        r_cards, horse_map, runs_by_hid, trials_by_hid, weather_row, odds_row = self._build_fixture_field()
        # 將領放馬設於 10 檔，確保非塞車狀態會使用 tactic override note
        lead_card = r_cards[0]
        lead_card["原排檔"] = "10"
        lead_card["實質檔位"] = "10"
        for rr in runs_by_hid[lead_card["horse_id"]]:
            rr["沿途走位"] = "1 1 1 1"
        tac = {
            "pace_override": "SLOW",
            "tactical_overrides": [
                {"no": int(lead_card["馬號"]), "early_shift": -2.0, "style_override": "領放", "pref_lane": 1, "note": "10檔切入慢放"}
            ],
        }
        res = analyze_race_quant(
            1, r_cards, horse_map, runs_by_hid, trials_by_hid, {}, weather_row, odds_row, [], "2026/12/29",
            tactical_overrides=tac,
        )
        lead_h = next(x for x in res["ranked_runners"] if x["hno"] == lead_card["馬號"])
        self.assertEqual(lead_h["tactic"], "10檔切入慢放")
        self.assertNotIn("10檔10檔", lead_h["tactic"])

    def test_cloud_dispatch_contender_matrix_and_action_guardrail(self):
        from scripts import cloud_dispatch

        sample_race = {
            "race_no": 7,
            "race_class": "第三班",
            "qin_top": ["3-7:3.9", "5-7:10.0", "7-8:23.0"],
            "qin_all": {"3-7": 3.9, "5-7": 10.0, "7-8": 23.0, "5-8": 93.0, "3-5": 15.0, "3-8": 37.0},
            "qpl_all": {"3-7": 1.9, "5-7": 4.2, "7-8": 9.2, "5-8": 23.0},
            "runners": [
                {"no": 3, "win": 4.2, "trip_physics": {"mc_top2_pct": 5.0}},
                {"no": 5, "win": 7.4, "trip_physics": {"mc_top2_pct": 32.0}},
                {"no": 7, "win": 2.8, "trip_physics": {"mc_top2_pct": 22.3}},
                {"no": 8, "win": 8.1, "trip_physics": {"mc_top2_pct": 29.3}},
                {"no": 10, "win": 17.0, "trip_physics": {"mc_top2_pct": 21.3}},
            ],
        }
        dash = {"meta": {"race_date": "2026/12/29"}, "races": [sample_race]}

        # 1) dossier 實力馬 QIN_ALL 矩陣必須印出不在 qin_top 的高賠第3注 5-8:93.0(PQ23.0)
        mat = cloud_dispatch._format_contender_odds_matrix(sample_race)
        self.assertIn("CONTENDER_QIN_ALL", mat)
        self.assertIn("5-8:93.0(PQ23.0)", mat)
        self.assertIn("5-7:10.0(PQ4.2)", mat)

        # 2) 非五班明明達標 ACTION (均價42.0/最低10.0) 且被砍第3注 5-8 雙方 MC>=15%，誤寫 MICRO 必須被擋下
        bad_micro = {
            "races": {
                "7": {
                    "status": "MICRO",
                    "core_horse_numbers": [7, 5, 8],
                    "bet_combo": "連贏Q 5號細水長流 - 7號金錢遊戲 (實賠 10.0 倍) ＋ 連贏Q 7號金錢遊戲 - 8號天時威威 (實賠 23.0 倍)",
                }
            }
        }
        with self.assertRaises(ValueError) as ctx:
            cloud_dispatch._validate_gemini_import_guardrails(bad_micro, dashboard_data=dash, race_date="2026/12/29")
        self.assertIn("防錯殺ACTION守門員", str(ctx.exception))
        self.assertIn("5-8", str(ctx.exception))

        # 3) 升級 ACTION 則正常放行
        good_action = {"races": {"7": {**bad_micro["races"]["7"], "status": "ACTION"}}}
        cloud_dispatch._validate_gemini_import_guardrails(good_action, dashboard_data=dash, race_date="2026/12/29")

        # 4) 顯式填寫 micro_skip_3rd_reason 時允許放行
        explained_micro = {
            "races": {"7": {**bad_micro["races"]["7"], "micro_skip_3rd_reason": "5與8跑法互斥"}}
        }
        cloud_dispatch._validate_gemini_import_guardrails(explained_micro, dashboard_data=dash, race_date="2026/12/29")

        # 5) 第五班同樣受防錯殺 ACTION 守門員保護（不再豁免）
        c5_dash = {"meta": {"race_date": "2026/12/29"}, "races": [{**sample_race, "race_class": "第五班"}]}
        with self.assertRaises(ValueError) as ctx_c5:
            cloud_dispatch._validate_gemini_import_guardrails(bad_micro, dashboard_data=c5_dash, race_date="2026/12/29")
        self.assertIn("防錯殺ACTION守門員", str(ctx_c5.exception))

        # 6) 新門檻 >=8.5x（冷門無上限）/ 最低 >= 5.0x 亦會攔截誤降 MICRO（包含均價 9.5 與高賠均價 95.0）
        low_sweet_race = {
            **sample_race,
            "qin_all": {"5-7": 5.1, "7-8": 9.4, "5-8": 14.0},
        }
        low_sweet_dash = {"meta": {"race_date": "2026/12/29"}, "races": [low_sweet_race]}
        with self.assertRaises(ValueError) as ctx2:
            cloud_dispatch._validate_gemini_import_guardrails(bad_micro, dashboard_data=low_sweet_dash, race_date="2026/12/29")
        self.assertIn(">=8.5倍", str(ctx2.exception))

        high_longshot_race = {
            **sample_race,
            "qin_all": {"5-7": 15.0, "7-8": 90.0, "5-8": 180.0},
        }
        high_longshot_dash = {"meta": {"race_date": "2026/12/29"}, "races": [high_longshot_race]}
        with self.assertRaises(ValueError) as ctx3:
            cloud_dispatch._validate_gemini_import_guardrails(bad_micro, dashboard_data=high_longshot_dash, race_date="2026/12/29")
        self.assertIn("防錯殺ACTION守門員", str(ctx3.exception))

    def test_p0_surface_weighting_overall_speed_and_beaten_margin(self):
        from hkjc_quant import compute_last400_profile, parse_beaten_lengths

        self.assertEqual(parse_beaten_lengths("-", "01"), 0.0)
        self.assertEqual(parse_beaten_lengths("鼻位", "02"), 0.05)
        self.assertEqual(parse_beaten_lengths("1-1/4", "03"), 1.25)
        self.assertEqual(parse_beaten_lengths("3/4", "02"), 0.75)
        self.assertEqual(parse_beaten_lengths("多位", "12"), 12.0)

        std_lookup = {
            ("ST_TURF", 2000, "第四班"): {"std_sec": 122.0, "std_400": 23.6},
            ("HV_TURF", 1800, "第四班"): {"std_sec": 110.0, "std_400": 23.8},
        }
        # 馬 A：沙田 2000m 貼近標準時間且僅負半馬位；馬 B：同末400秒數但純谷草且大敗 8 個馬位
        runs_a = [
            {
                "日期": "2026/12/15", "馬場跑道": '沙田草地"B+2"', "途程": "2000", "班次": "第四班",
                "掛牌": "好", "名次": "02", "頭馬距離": "1/2", "完賽秒數": "121.80", "末400秒數": "23.50", "同場末400排名": "2",
            }
        ]
        runs_b = [
            {
                "日期": "2026/12/15", "馬場跑道": '跑馬地草地"C"', "途程": "1800", "班次": "第四班",
                "掛牌": "好", "名次": "10", "頭馬距離": "8", "完賽秒數": "111.80", "末400秒數": "23.50", "同場末400排名": "2",
            }
        ]
        pa = compute_last400_profile(runs_a, [], {}, {}, std_lookup, "ST_TURF", 2000, "第四班", 23.6, enable_p0_surface_speed=True)
        pb = compute_last400_profile(runs_b, [], {}, {}, std_lookup, "ST_TURF", 2000, "第四班", 23.6, enable_p0_surface_speed=True)
        self.assertEqual(pa["same_surface_runs"], 1)
        self.assertEqual(pb["same_surface_runs"], 0)
        self.assertLess(pa["base_last400"], pb["base_last400"] - 0.10)

    def test_p0_scissor_odds_and_recent_injury_layoff_penalty(self):
        from hkjc_quant import analyze_race_quant, compute_layoff_days, parse_recent_vet_days

        self.assertEqual(parse_recent_vet_days("極速神影 05/10/2026 左後腿不良於行 22/10/2026", "2027/01/01"), 71)
        self.assertEqual(
            parse_recent_vet_days("20/12/2026 驗血正常 | 01/03/2026 流鼻血", "2027/01/01", keywords=("流鼻血", "不良於行")),
            306,
        )
        self.assertEqual(compute_layoff_days([{"日期": "2026-09-27"}], "2027/01/01"), 96)
        self.assertEqual(
            compute_layoff_days([{"日期": "2026-06-01"}, {"日期": "2026-12-18"}], "2027/01/01"),
            14,
        )

        cards = []
        hmap = {}
        rmap = {}
        tmap = {}
        for i in range(1, 7):
            hid = f"H{i}"
            cards.append({
                "馬號": str(i), "horse_id": hid, "馬名": f"馬{i}", "原排檔": str(i), "實質檔位": str(i),
                "負磅": "125", "騎師": "田泰安", "配備": "B", "晨操14日快操": "10", "騎師親試": "否/助手",
                "馬場欄位": 'ST (草地"B+2"賽道)', "途程": "1400", "班次": "第四班",
                "獸醫摘要": "馬2 05/10/2026 左後腿不良於行" if i == 2 else "",
            })
            hmap[hid] = {"現時評分": "50", "季初評分": "50", "出生地/馬齡": "澳洲 / 4"}
            rmap[hid] = [{
                "日期": "2026/09/27" if i == 2 else "2026/12/15",
                "馬場跑道": '沙田草地"B+2"', "途程": "1400", "班次": "第四班", "掛牌": "好",
                "名次": "04", "頭馬距離": "2", "實際負磅": "125", "沿途走位": "5 5 5 4",
                "完賽秒數": "82.20", "末400秒數": "23.10", "同場末400排名": "3",
            }]
            tmap[hid] = []
        # #1 觸發強位置剪刀差 (W11.0 / P1.8)；#2 觸發近期傷癒久休96日無親試；#3 基準對照；#4 60倍自然比例不應誤觸發
        odds_row = {
            "獨贏賠率(WIN)": "1:11.0 | 2:5.0 | 3:11.0 | 4:60.0 | 5:8.0 | 6:9.0",
            "位置賠率(PLA)": "1:1.8 | 2:2.0 | 3:3.5 | 4:11.0 | 5:2.8 | 6:3.0",
            "熱門變動與落飛提示": "賠率平穩",
            "連贏完整矩陣(QIN_ALL)": "",
            "位置Q完整矩陣(QPL_ALL)": "",
        }
        res = analyze_race_quant(
            6, cards, hmap, rmap, tmap, {}, {"草地掛牌": "好地", "直路風向風速": "西北 10km/h"}, odds_row, [], "2027/01/01"
        )
        by_no = {x["hno"]: x for x in res["ranked_runners"]}
        self.assertTrue(any("位置剪刀差真錢" in h for h in by_no["1"]["highlights"]))
        self.assertTrue(any("傷癒久休96日無親試" in rk for rk in by_no["2"]["risks"]))
        self.assertFalse(any("位置剪刀差" in h for h in by_no["4"]["highlights"]))
        self.assertLess(by_no["1"]["adj_last400"], by_no["3"]["adj_last400"])
        self.assertGreater(by_no["2"]["adj_last400"], by_no["3"]["adj_last400"] + 0.12)

    def test_uncapped_longshots_scissor_ev_pairs_and_pace_balance(self):
        from hkjc_quant import analyze_race_quant

        cards, hmap, rmap, tmap = [], {}, {}, {}
        for i in range(1, 7):
            hid = f"UL{i}"
            cards.append({
                "馬號": str(i), "horse_id": hid, "馬名": f"冷駒{i}", "原排檔": str(i), "實質檔位": str(i),
                "負磅": "122", "騎師": "布文", "配備": "B", "晨操14日快操": "10", "騎師親試": "是/布文",
                "馬場欄位": 'ST (草地"C+3"賽道)', "途程": "1400", "班次": "第五班", "獸醫摘要": "",
            })
            hmap[hid] = {"現時評分": "38", "季初評分": "38", "出生地/馬齡": "澳洲 / 5"}
            # #5 為 45 倍單騎領放馬（有強剪刀差與快末段支撐），其餘全為後追馬
            rmap[hid] = [{
                "日期": "2026/12/15", "馬場跑道": '沙田草地"C+3"', "途程": "1400", "班次": "第五班",
                "掛牌": "好", "名次": "03" if i == 5 else "05", "頭馬距離": "1" if i == 5 else "3",
                "實際負磅": "122", "沿途走位": "1 1 1 2" if i == 5 else "10 10 9 6",
                "完賽秒數": "82.10", "末400秒數": "22.85" if i == 5 else "23.25", "同場末400排名": "2",
            }]
            tmap[hid] = []

        # #5 為 45 倍冷門但位置僅 2.2 倍（>30x 不封頂仍觸發強位置剪刀差），#6 為 60x/11x 自然比例不觸發
        # QIN_ALL 含 120 倍冷門配對，不應因 >85x 被 top_ev_pairs 濾走
        odds_row = {
            "獨贏賠率(WIN)": "1:3.5 | 2:4.5 | 3:6.0 | 4:8.0 | 5:45.0 | 6:60.0",
            "位置賠率(PLA)": "1:1.6 | 2:1.9 | 3:2.2 | 4:2.5 | 5:2.2 | 6:11.0",
            "熱門變動與落飛提示": "🔥累積落飛:5號(開盤70.0→45.0, -36%)",
            "連贏完整矩陣(QIN_ALL)": "1-2:8.5 | 1-5:120.0 | 2-5:140.0 | 1-3:12.0 | 2-3:16.0",
            "位置Q完整矩陣(QPL_ALL)": "1-5:32.0 | 2-5:38.0",
        }
        res = analyze_race_quant(
            1, cards, hmap, rmap, tmap, {}, {"草地掛牌": "好地", "直路風向風速": "西北 8km/h"}, odds_row, [], "2027/01/01"
        )
        by_no = {x["hno"]: x for x in res["ranked_runners"]}
        self.assertTrue(any("位置剪刀差真錢" in h for h in by_no["5"]["highlights"]))
        self.assertTrue(any("冷門落飛支持" in h for h in by_no["5"]["highlights"]))
        self.assertFalse(any("位置剪刀差" in h for h in by_no["6"]["highlights"]))
        # 驗證 top_ev_pairs 不因 >85x 丟棄有真實 MC 機率的冷門配對
        top_ev_pairs = res["mc_summary"].get("top_ev_pairs", [])
        self.assertTrue(
            any(p["q_odds"] >= 120.0 for p in top_ev_pairs),
            f"Expected >=120x supported longshot pair in top_ev_pairs, got {top_ev_pairs}",
        )

    def test_scraper_localresult_fallback_and_uncapped_steam_threshold(self):
        import ast
        import re as _re
        from html.parser import HTMLParser
        from pathlib import Path

        try:
            from bs4 import BeautifulSoup
        except ImportError:
            class _MiniNode:
                def __init__(self, tag, attrs=None):
                    self.tag = tag
                    self.attrs = dict(attrs or {})
                    self.children = []
                    self.text_parts = []

                def __getitem__(self, key):
                    return self.attrs[key]

                def get_text(self, sep="", strip=False):
                    parts = []
                    for c in self.children:
                        if isinstance(c, str):
                            t = c.strip() if strip else c
                            if t:
                                parts.append(t)
                        else:
                            t = c.get_text(sep, strip=strip)
                            if t:
                                parts.append(t)
                    out = sep.join(parts)
                    return out.strip() if strip else out

                def find_all(self, tags, href=None):
                    tag_set = {tags} if isinstance(tags, str) else set(tags)
                    found = []
                    for c in self.children:
                        if isinstance(c, _MiniNode):
                            if c.tag in tag_set:
                                if href is None or ("href" in c.attrs and href.search(c.attrs["href"])):
                                    found.append(c)
                            found.extend(c.find_all(tags, href=href))
                    return found

                def find(self, tag, href=None):
                    res = self.find_all(tag, href=href)
                    return res[0] if res else None

            class _MiniParser(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.root = _MiniNode("root")
                    self.stack = [self.root]

                def handle_starttag(self, tag, attrs):
                    node = _MiniNode(tag.lower(), attrs)
                    self.stack[-1].children.append(node)
                    self.stack.append(node)

                def handle_endtag(self, tag):
                    if len(self.stack) > 1:
                        self.stack.pop()

                def handle_data(self, data):
                    self.stack[-1].children.append(data)

            def BeautifulSoup(markup, _parser="html.parser"):
                p = _MiniParser()
                p.feed(markup)
                return p.root

        src = Path("scraper.py").read_text(encoding="utf-8")
        # 1) 驗證 scraper.py 落飛警報已移除 <=35x / <=30x 封頂
        self.assertIn("pct_open <= -25.0 and new_v > 35.0", src)
        self.assertIn("pct_prev <= -20.0 and new_v > 30.0", src)

        # 2) AST 載入 parse_localresult_html_to_runs 與相依工具，驗證 29 欄賽績補齊格式
        tree = ast.parse(src)
        needed = {"parse_int", "time_str_to_seconds", "parse_localresult_html_to_runs"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in needed]
        ns = {"re": _re, "BeautifulSoup": BeautifulSoup}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "scraper.py", "exec"), ns)
        parse_fn = ns["parse_localresult_html_to_runs"]

        sample_html = """
        <html><body>
          <div>第 11 場 (327)</div>
          <div>第三班 - 1400米 - (80-60) 場地狀況 : 好地 賽道 : 草地 - "C+3" 賽道</div>
          <table>
            <tr>
              <th>名次</th><th>馬號</th><th>馬名</th><th>騎師</th><th>練馬師</th>
              <th>實際負磅</th><th>排位體重</th><th>檔位</th><th>頭馬距離</th>
              <th>沿途走位</th><th>完成時間</th><th>獨贏賠率</th>
            </tr>
            <tr>
              <td>1</td><td>6</td>
              <td><a href="/racing/information/Chinese/Horse/Horse.aspx?HorseId=HK_2024_K123">大冷奇兵 (K123)</a></td>
              <td>巴度</td><td>蔡約翰</td><td>122</td><td>1105</td><td>12</td><td>-</td>
              <td><div>2</div><div>2</div><div>1</div></td><td>1:21.74</td><td>19</td>
            </tr>
            <tr>
              <td>2</td><td>14</td>
              <td><a href="/racing/information/Chinese/Horse/Horse.aspx?HorseId=HK_2024_K456">已入庫馬 (K456)</a></td>
              <td>潘頓</td><td>呂健威</td><td>126</td><td>1088</td><td>3</td><td>頸位</td>
              <td><div>5</div><div>4</div><div>2</div></td><td>1:21.79</td><td>3.2</td>
            </tr>
            <tr>
              <td>WV</td><td>8</td>
              <td><a href="/racing/information/Chinese/Horse/Horse.aspx?HorseId=HK_2024_K789">退出馬 (K789)</a></td>
              <td>田泰安</td><td>方嘉柏</td><td>120</td><td>---</td><td>8</td><td>---</td>
              <td>---</td><td>---</td><td>---</td>
            </tr>
          </table>
        </body></html>
        """
        day_cards = {
            "HK_2024_K123": {"場次": "11", "馬場欄位": 'ST (草地"C+3"賽道)', "途程": "1400", "班次": "第三班", "馬名": "大冷奇兵", "配備": "B"},
            "HK_2024_K456": {"場次": "11", "馬場欄位": 'ST (草地"C+3"賽道)', "途程": "1400", "班次": "第三班", "馬名": "已入庫馬", "配備": ""},
        }
        rows = parse_fn(
            sample_html,
            "https://racing.hkjc.com/zh-hk/local/information/localresults?racedate=2027/01/01&Racecourse=ST&RaceNo=11",
            "2027/01/01",
            rc="ST",
            day_cards_by_hid=day_cards,
            existing_hids={"HK_2024_K456"},
            rating_by_hid={"HK_2024_K123": 72},
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(len(row), 29)
        self.assertEqual(row[0], "2627_327_K123")
        self.assertEqual(row[1], "HK_2024_K123")
        self.assertEqual(row[2], "K123")
        self.assertEqual(row[3], "大冷奇兵")
        self.assertEqual(row[4], "26/27")
        self.assertEqual(row[5], 327)
        self.assertEqual(row[6], "2027-01-01")
        self.assertEqual(row[7], "1")
        self.assertEqual(row[8], '沙田 / 草 / "C+3"')
        self.assertEqual(row[9], 1400)
        self.assertEqual(row[10], "好地")
        self.assertEqual(row[11], "第三班")
        self.assertEqual(row[12], 12)
        self.assertEqual(row[13], 72)
        self.assertEqual(row[16], "19")
        self.assertEqual(row[17], 122)
        self.assertEqual(row[18], "2 2 1")
        self.assertEqual(row[20], 81.74)
        self.assertEqual(row[21], 1105)
        self.assertEqual(row[22], "B")


if __name__ == "__main__":
    unittest.main()

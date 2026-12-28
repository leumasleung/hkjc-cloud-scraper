#!/usr/bin/env python3
"""Antigravity Cloud (Remote Agent) 專用一條龍工具 (scripts/cloud_dispatch.py)。

純 Python 3 標準庫實作（免 pip install、免預裝 gh CLI），專供 Antigravity Cloud
Linux 容器／手機 App／Web 版 Remote Agent 執行：
  1. 觸發 GitHub Actions 抓取最新馬會天氣與賠率 (weather / prerace / postrace / build_html)
  2. 拉取最新 dashboard_data.json 並印出指定場次全量濃縮數據簡報 (dossier)
  3. 將旗艦 Gemini 推演 JSON 經 import_gemini 永久寫入 Google Sheets（自動加鎖）並更新 GitHub Pages
  4. 產出全日賽果 vs 推介核對表 (postmortem)

所需環境變數（於 Antigravity Remote Project 的 Network Secrets / Env Vars 設定）：
  GH_TOKEN  — GitHub Fine-grained PAT（僅需此 Repo 之 Actions: Read & write、Contents: Read）
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HKT = timezone(timedelta(hours=8))

REPO = os.getenv("HKJC_GITHUB_REPO", "leumasleung/hkjc-cloud-scraper").strip()
WORKFLOW_FILE = "hkjc_auto.yml"
DASHBOARD_RAW_URL = f"https://raw.githubusercontent.com/{REPO}/main/dashboard_data.json"
DASHBOARD_PAGES_URL = f"https://{REPO.split('/')[0]}.github.io/{REPO.split('/')[1]}/"


def _get_token() -> str:
    tok = (os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
    if not tok:
        raise RuntimeError(
            "找不到環境變數 GH_TOKEN（或 GITHUB_TOKEN）。"
            "請在 Antigravity Remote Project 的 Environment Settings -> Secrets 新增 GH_TOKEN"
            "（GitHub Fine-grained PAT，權限：Actions Read & write + Contents Read）。"
        )
    return tok


def _gh_request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    token = _get_token()
    url = f"https://api.github.com{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "hkjc-antigravity-cloud-dispatch",
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"GitHub API {method} {path} 失敗 (HTTP {e.code}): {err_txt}") from e


def _latest_run() -> dict | None:
    _, data = _gh_request("GET", f"/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/runs?per_page=5")
    runs = data.get("workflow_runs") or []
    return runs[0] if runs else None


def _dispatch_and_optionally_wait(inputs: dict, wait: bool, timeout_sec: int = 420) -> None:
    prev_run = _latest_run()
    prev_id = prev_run["id"] if prev_run else 0

    status, _ = _gh_request(
        "POST",
        f"/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches",
        {"ref": "main", "inputs": inputs},
    )
    print(f"[GitHub Actions] 已成功派發 run_mode={inputs.get('run_mode')} (HTTP {status})")
    if not wait:
        return

    run_id = 0
    run_url = ""
    for _ in range(24):
        time.sleep(2.5)
        cur = _latest_run()
        if cur and cur["id"] != prev_id:
            run_id = cur["id"]
            run_url = cur.get("html_url", "")
            break

    if not run_id:
        print("[警告] 暫未偵測到新啟動的 Run ID，請稍後執行 status 確認。")
        return

    print(f"[追蹤進度] Run ID: {run_id} | {run_url}")
    t0 = time.time()
    last_state = ""
    while time.time() - t0 < timeout_sec:
        _, run_info = _gh_request("GET", f"/repos/{REPO}/actions/runs/{run_id}")
        st = run_info.get("status", "")
        conc = run_info.get("conclusion", "")
        state_lbl = f"{st}/{conc or '-'}"
        if state_lbl != last_state:
            elapsed = int(time.time() - t0)
            print(f"  [{elapsed:3d}s] 狀態：{state_lbl}")
            last_state = state_lbl
        if st == "completed":
            if conc == "success":
                print(f"[完成] Workflow 執行成功！即時儀表板：{DASHBOARD_PAGES_URL}")
                return
            raise RuntimeError(f"Workflow 執行結束但未成功 (conclusion={conc})：{run_url}")
        time.sleep(5)
    raise TimeoutError(f"等待 Run {run_id} 逾時 ({timeout_sec}s)，請檢查：{run_url}")


def _fetch_dashboard_json() -> dict:
    url = f"{DASHBOARD_RAW_URL}?t={int(time.time())}"
    req = urllib.request.Request(url, headers={"User-Agent": "hkjc-antigravity-cloud-dispatch"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_race_spec(spec: str, available: list[int]) -> list[int]:
    if not spec.strip():
        return available
    wanted: set[int] = set()
    for part in spec.split(","):
        p = part.strip()
        if "-" in p:
            a, b = p.split("-", 1)
            if a.isdigit() and b.isdigit():
                wanted.update(range(int(a), int(b) + 1))
        elif p.isdigit():
            wanted.add(int(p))
    return [r for r in available if r in wanted]


def cmd_trigger(args: argparse.Namespace) -> None:
    inputs = {
        "run_mode": args.mode,
        "force_ai": "true" if args.force_ai else "false",
    }
    if args.races:
        inputs["target_races"] = args.races
    if args.date:
        inputs["race_date"] = args.date
    _dispatch_and_optionally_wait(inputs, wait=args.wait, timeout_sec=args.timeout)


def _chunk_gemini_import_payloads(parsed: dict, max_bytes: int = 60000) -> list[str]:
    """確保寫入 GitHub Actions workflow_dispatch 的 JSON <= 60KB（避開 65KB 上限 HTTP 422）；多場過大時自動分批。"""
    compact = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) <= max_bytes:
        return [compact]

    races_obj = parsed.get("races")
    if isinstance(races_obj, dict) and len(races_obj) > 1:
        def _rk(k: str):
            return (0, int(k)) if str(k).isdigit() else (1, str(k))

        chunks: list[str] = []
        cur: dict = {}
        for rk in sorted(races_obj.keys(), key=_rk):
            cand_dict = {**cur, rk: races_obj[rk]}
            cand_str = json.dumps({"races": cand_dict}, ensure_ascii=False, separators=(",", ":"))
            if len(cand_str.encode("utf-8")) <= max_bytes:
                cur = cand_dict
            else:
                if cur:
                    chunks.append(json.dumps({"races": cur}, ensure_ascii=False, separators=(",", ":")))
                single_str = json.dumps({"races": {rk: races_obj[rk]}}, ensure_ascii=False, separators=(",", ":"))
                if len(single_str.encode("utf-8")) > max_bytes:
                    raise ValueError(
                        f"單場 R{rk} JSON 大小 ({len(single_str.encode('utf-8'))} bytes) 已超過 GitHub Actions 上限 ({max_bytes} bytes)。"
                    )
                cur = {rk: races_obj[rk]}
        if cur:
            chunks.append(json.dumps({"races": cur}, ensure_ascii=False, separators=(",", ":")))
        return chunks

    raise ValueError(
        f"匯入 JSON 大小 ({len(compact.encode('utf-8'))} bytes) 超過 GitHub Actions workflow_dispatch 安全上限 ({max_bytes} bytes)。"
    )


def cmd_import_gemini(args: argparse.Namespace) -> None:
    with open(args.file, "r", encoding="utf-8") as f:
        raw_txt = f.read().strip()
    parsed = json.loads(raw_txt)
    if not isinstance(parsed, dict) or not (parsed.get("races") or "status" in parsed):
        raise ValueError("JSON 格式必須為 {\"races\": {\"1\": {...}}} 或單場推演物件。")
    chunks = _chunk_gemini_import_payloads(parsed)
    race_date = (getattr(args, "date", "") or "").strip()
    if len(chunks) > 1:
        print(f"[匯入旗艦 Gemini] Payload 超過 60KB，自動拆分為 {len(chunks)} 批循序寫入（自動加鎖【Gemini旗艦鎖定】）...")
    for idx, chunk in enumerate(chunks, start=1):
        size_b = len(chunk.encode("utf-8"))
        tag = f"（第 {idx}/{len(chunks)} 批）" if len(chunks) > 1 else ""
        print(f"[匯入旗艦 Gemini]{tag} 準備寫入 {size_b} bytes...")
        inputs = {"run_mode": "import_gemini", "manual_gemini_json": chunk}
        if race_date:
            inputs["race_date"] = race_date
        must_wait = args.wait or (idx < len(chunks))
        _dispatch_and_optionally_wait(
            inputs,
            wait=must_wait,
            timeout_sec=args.timeout,
        )


def cmd_dossier(args: argparse.Namespace) -> None:
    data = _fetch_dashboard_json()
    meta = data.get("meta") or {}
    print(f"META: 賽日={meta.get('race_date')} | 場地={meta.get('rail')} | 掛牌={meta.get('going')}")
    print(
        f"WEATHER: {meta.get('wind')} | {meta.get('weather_summary')} | "
        f"賠率={meta.get('odds_updated_at')} | 天氣={meta.get('weather_updated_at')} | AI={meta.get('ai_updated_at')}"
    )
    if meta.get("track_bias"):
        print("TRACK_BIAS: " + json.dumps(meta["track_bias"], ensure_ascii=False))

    # 賠率新鮮度檢查（距今 >25 分鐘且非完場歸檔時主動警示；建議開跑前 15-20 分鐘才鎖定）
    now_hkt = datetime.now(HKT)
    rdate_norm = str(meta.get("race_date", "")).replace("-", "/").strip()
    today_hkt = now_hkt.strftime("%Y/%m/%d")
    tb_note = str((meta.get("track_bias") or {}).get("override_note", ""))
    odds_at = str(meta.get("odds_updated_at") or "").strip()
    if rdate_norm == today_hkt and "全日完場歸檔" not in tb_note:
        m_ts = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", odds_at)
        if m_ts:
            try:
                odds_dt = datetime.strptime(m_ts.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=HKT)
                mins_ago = int((now_hkt - odds_dt).total_seconds() // 60)
                if mins_ago > 25:
                    print(
                        f"⚠️ [賠率過時警示] 最新賠率快照已逾 {mins_ago} 分鐘（{odds_at}），"
                        f"開跑前 15–20 分鐘分析鎖定前請先執行 python3 scripts/cloud_dispatch.py trigger --mode weather_light --date {today_hkt} --wait "
                        "刷新臨場賠率，嚴防「早盤假落飛／臨場派貨」陷阱！"
                    )
            except ValueError:
                pass

    races = data.get("races") or []
    avail = [int(r["race_no"]) for r in races if str(r.get("race_no", "")).isdigit()]
    picked = set(_parse_race_spec(args.races, avail))

    for r in races:
        rno = int(r.get("race_no", 0))
        if rno not in picked:
            continue
        print("=" * 48)
        print(
            f"R{rno} | {r.get('course')} | {r.get('distance')}m | {r.get('race_class')} | "
            f"std400={r.get('std_final_400')} | top3={r.get('top3_win')} | steam={r.get('steam_alert')}"
        )
        print(f"QIN: {r.get('qin_top')}")
        print(f"QPL: {r.get('qpl_top')}")
        ps = r.get("physics_summary")
        if ps:
            ev_txt = ", ".join(f"{e['pair']}(EV:{e['ev']}/Q:{e['q_odds']})" for e in (ps.get("top_ev_pairs") or [])[:3])
            print(
                f"PHYSICS: {ps.get('pace_mix', '-')} | "
                f"高危熱:{ps.get('dangerous_fav') or '無'} | "
                f"塞車風險:{'、'.join(ps.get('top_traffic_risks') or []) or '無'} | "
                f"望空優選:{'、'.join(ps.get('best_clean_trips') or []) or '無'}"
                + (f" | MC-EV:{ev_txt}" if ev_txt else "")
            )
        if r.get("scratched_runners"):
            scr_txt = "、".join(
                f"#{s.get('no')}{s.get('name')}({s.get('draw')}檔·{s.get('reason','')})"
                for s in r["scratched_runners"]
            )
            print(f"SCRATCHED: {scr_txt}")
        for h in r.get("runners") or []:
            b = h.get("gemini_brief") or {}
            print(
                f"#{h.get('no')} {h.get('name')} | Draw:{h.get('draw')} | {b.get('weight_detail', h.get('weight'))} | "
                f"{h.get('jockey')}/{h.get('trainer')} | Gear:{h.get('gear')} | W:{h.get('win')} P:{h.get('pla')} | "
                f"JT:{h.get('jockey_trial')} | {b.get('rating_trend', '')}"
            )
            tp = h.get("trip_physics") or b.get("trip_physics")
            if tp:
                print(
                    f"   Trip2D: 均末{tp.get('avg_last400','-')}s({tp.get('avg_speed_kmh','-')}km/h) | "
                    f"走多路+{tp.get('extra_dist_m','-')}m({tp.get('extra_dist_sec','-')}s) 塞車+{tp.get('traffic_delay_sec','-')}s | "
                    f"塞車{tp.get('boxed_in_pct','-')}% 外疊{tp.get('wide_trip_pct','-')}% 望空{tp.get('clean_trip_pct','-')}% | "
                    f"MC W:{tp.get('mc_win_pct','-')}% Q:{tp.get('mc_top2_pct','-')}% P:{tp.get('mc_top3_pct','-')}% ({tp.get('tactic','')})"
                )
            print(f"   Recs: {b.get('records', '-')}")
            spec_txt = (b.get("special_factors") or "").strip()
            vet_txt = (h.get("vet_note") or b.get("vet_summary") or "").strip()
            if spec_txt or vet_txt:
                print(f"   Spec/Vet: {spec_txt} | {vet_txt}")
            for ru in (b.get("runs") or [])[:3]:
                print(f"   Run: {ru}")
            for tr in (b.get("trials") or [])[:1]:
                print(f"   Trial: {tr}")


def cmd_postmortem(args: argparse.Namespace) -> None:
    data = _fetch_dashboard_json()
    meta = data.get("meta") or {}
    rdate_ymd = str(meta.get("race_date", "")).replace("/", "-")
    print(f"賽日：{meta.get('race_date')} | 覆盤狀態：{json.dumps(meta.get('track_bias'), ensure_ascii=False)}")
    for r in data.get("races") or []:
        rows = []
        off_res = r.get("official_result") or []
        if off_res:
            for item in sorted(off_res, key=lambda x: x.get("pos", 99))[:4]:
                pos = item.get("pos", 99)
                l4_raw = str(item.get("last_400") or "-")
                l4_disp = f"{l4_raw}s" if (l4_raw not in ("", "-") and not l4_raw.endswith("s")) else l4_raw
                rows.append((
                    pos,
                    f"{pos}名:#{item.get('no')}{item.get('name')}({item.get('draw')}檔/W:{item.get('win_odds') or '-'}/"
                    f"走:{item.get('running_pos') or '-'}/{l4_disp})",
                ))
        else:
            # 向下相容舊版 dashboard_data.json
            for h in r.get("runners") or []:
                runs = (h.get("gemini_brief") or {}).get("runs") or []
                today_run = next((x for x in runs if str(x).startswith(rdate_ymd)), None)
                if today_run:
                    m_pos = re.search(r"名次:0?(\d+)", today_run)
                    pos = int(m_pos.group(1)) if m_pos else 99
                    m_w = re.search(r"獨贏:([^\s]+)", today_run)
                    m_rp = re.search(r"走位:(.+?)\s+時間:", today_run)
                    m_l4 = re.search(r"末400:([^\s]+)", today_run)
                    rows.append((
                        pos,
                        f"{pos}名:#{h.get('no')}{h.get('name')}({h.get('draw')}檔/W:{m_w.group(1) if m_w else '-'}/"
                        f"走:{m_rp.group(1) if m_rp else '-'}/{m_l4.group(1) if m_l4 else '-'})",
                    ))
        rows.sort(key=lambda x: x[0])
        top4 = " | ".join(x[1] for x in rows[:4]) or "尚無當日完場賽果"
        print(f"=== R{r.get('race_no')} ({r.get('course')} {r.get('distance')}m {r.get('race_class')}) ===")
        print(f"  RESULT: {top4}")
        print(f"  PICK  : [{r.get('status')}] {r.get('bet_combo')}")


def cmd_status(_args: argparse.Namespace) -> None:
    data = _fetch_dashboard_json()
    m = data.get("meta") or {}
    print(f"儀表板網址：{DASHBOARD_PAGES_URL}")
    print(f"賽日：{m.get('race_date')} | 統計：{m.get('db_stats')}")
    print(f"賠率更新：{m.get('odds_updated_at')} | 天氣更新：{m.get('weather_updated_at')} | AI更新：{m.get('ai_updated_at')}")
    if os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN"):
        _, runs_data = _gh_request("GET", f"/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/runs?per_page=5")
        print("最近 5 次 GitHub Actions 執行：")
        for r in runs_data.get("workflow_runs") or []:
            print(f"  #{r['id']} | {r['created_at']} | {r['event']} | {r['status']}/{r.get('conclusion') or '-'}")


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Antigravity Cloud Remote Agent 一條龍工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_trig = sub.add_parser("trigger", help="觸發 GitHub Actions 爬蟲或建置任務")
    p_trig.add_argument("--mode", required=True, choices=["weather_light", "weather", "prerace", "postrace", "build_html", "ai_only", "backtest", "full"])
    p_trig.add_argument("--races", default="", help="指定場次（選填）")
    p_trig.add_argument("--date", default="", help="指定賽日 YYYY/MM/DD（選填）")
    p_trig.add_argument("--force-ai", action="store_true", help="是否強制重算未鎖定場次")
    p_trig.add_argument("--wait", action="store_true", help="等待工作流執行完成")
    p_trig.add_argument("--timeout", type=int, default=420, help="等待逾時秒數")
    p_trig.set_defaults(func=cmd_trigger)

    p_imp = sub.add_parser("import-gemini", help="將旗艦 Gemini 分析 JSON 永久寫入雲端並自動加鎖")
    p_imp.add_argument("--file", required=True, help="包含 {\"races\": {...}} 的 JSON 檔案路徑")
    p_imp.add_argument("--date", default="", help="指定賽日 YYYY/MM/DD（選填）")
    p_imp.add_argument("--wait", action="store_true", help="等待寫入與網頁同步完成")
    p_imp.add_argument("--timeout", type=int, default=180, help="等待逾時秒數")
    p_imp.set_defaults(func=cmd_import_gemini)

    p_dos = sub.add_parser("dossier", help="拉取最新 dashboard_data.json 並印出指定場次全量簡報")
    p_dos.add_argument("--races", default="", help="指定場次，例如 1-3 或 7,8,9（留空印全部）")
    p_dos.set_defaults(func=cmd_dossier)

    p_pm = sub.add_parser("postmortem", help="核對今日已完場賽果 vs 推介")
    p_pm.set_defaults(func=cmd_postmortem)

    p_st = sub.add_parser("status", help="檢視最新儀表板時間戳與 GitHub Actions 狀態")
    p_st.set_defaults(func=cmd_status)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

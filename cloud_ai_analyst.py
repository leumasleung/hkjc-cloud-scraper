"""HKJC v6.4 全雲端 AI 自動分析與場中滾動覆盤主程式 (cloud_ai_analyst.py)。

專為香港用戶全雲端免費執行而設，支援多供應商自動路由（免 VPN、免信用卡）：
1. 首選：OpenRouter 免費路由 (OPENROUTER_API_KEY -> openrouter/free 及多款 :free 模型，香港直連免信用卡)
2. 次選：任何 OpenAI 相容介面 (OPENAI_API_KEY + OPENAI_BASE_URL，如 Cloudflare Workers AI / SiliconFlow / DeepSeek)
3. 備選：Gemini API (GEMINI_API_KEY)
4. 零金鑰保底：若未設定任何 API Key 或免費額度繁忙，自動以 hkjc_quant.py v6.4 物理引擎輸出完整 18 欄建議，絕不停擺。

內建「多場次打包推理（每批最多 4 場 = 全日 11 場僅需 3 次 API 呼叫）」與「重大異動重算節流」，
確保每日總呼叫次數遠低於免費層每日 50 次上限。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

# 強制即時輸出 Log 到 GitHub Actions 畫面（關閉 Python 預設 8KB 緩衝，方便即時看到每一場進度）
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

import google.auth
from google.oauth2 import service_account
import gspread
from gspread.utils import rowcol_to_a1
import requests

from hkjc_quant import (
    analyze_inday_postmortem_quant,
    analyze_race_quant,
    compute_empirical_standards,
    filter_records_before_date,
    get_pair_odds,
    norm_date,
    normalize_tactical_overrides,
    parse_odds_cell_map,
    safe_int,
)


def extract_tactical_feedback(ai_json: dict | None) -> dict | None:
    """從 AI 推理 JSON 擷取選填之 pace_override / tactical_overrides 戰術回饋供物理引擎重算。"""
    if not isinstance(ai_json, dict):
        return None
    tac_raw = {
        "pace_override": ai_json.get("pace_override", ""),
        "tactical_overrides": ai_json.get("tactical_overrides"),
    }
    norm = normalize_tactical_overrides(tac_raw)
    if not norm["active"]:
        return None
    return tac_raw


HKT = timezone(timedelta(hours=8))


def _parse_hkt_dt(raw: str) -> datetime | None:
    txt = str(raw or "").replace("HKT", "").strip()
    if not txt:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=HKT)
        except ValueError:
            continue
    return None


def _infer_r1_dt(target_date: str, weather_rows: list[dict]) -> datetime | None:
    best_cap: datetime | None = None
    best_r1: datetime | None = None
    for row in weather_rows or []:
        if norm_date(row.get("賽日")) != target_date:
            continue
        cap_dt = _parse_hkt_dt(row.get("擷取時間(HKT)", ""))
        mins_raw = str(row.get("距首場開賽(分鐘)", "")).strip()
        if not cap_dt or not mins_raw:
            continue
        try:
            mins_val = float(mins_raw)
        except ValueError:
            continue
        if best_cap is None or cap_dt >= best_cap:
            best_cap = cap_dt
            best_r1 = cap_dt + timedelta(minutes=int(round(mins_val)))
    return best_r1


def resolve_schedule_decision(
    slot: str,
    now_hkt: datetime,
    card_dates: list[str],
    weather_rows: list[dict],
    ai_rows: list[dict],
) -> tuple[str, str]:
    """自動偵測賽日（不限星期幾，兼容假期日/夜賽）並分流輕量 weather_light / 關鍵窗口 AI / skip。"""
    today_hkt = now_hkt.strftime("%Y/%m/%d")
    yesterday_hkt = (now_hkt - timedelta(days=1)).strftime("%Y/%m/%d")
    is_today_raceday = any(norm_date(d) == today_hkt for d in (card_dates or []))
    is_yesterday_raceday = any(norm_date(d) == yesterday_hkt for d in (card_dates or []))

    r1_dt = _infer_r1_dt(today_hkt, weather_rows)
    mins_to_r1 = ((r1_dt - now_hkt).total_seconds() / 60.0) if r1_dt else None

    if slot == "prerace_am":
        return ("prerace", "每日早間全庫同步與初盤分析")

    if slot == "prerace_pm":
        if not is_today_raceday:
            return ("prerace", "非賽日傍晚同步下期排位與開盤")
        if mins_to_r1 is not None and -320 <= mins_to_r1 <= 140:
            return ("weather_light", "賽日比賽窗口內改走輕量純天氣＋賠率")
        return ("skip", "賽日已完場或非傍晚開賽，略過重複 prerace")

    if slot == "poll":
        if not is_today_raceday:
            return ("skip", "今日非賽日，跳過輪詢")
        if mins_to_r1 is not None:
            if mins_to_r1 > 140:
                return ("skip", f"距首場尚餘 {int(mins_to_r1)} 分鐘（早於開跑前2小時窗口），跳過")
            if mins_to_r1 < -320:
                return ("skip", "當日賽事已逾完場窗口，交由 postrace 處理")

        latest_ai_dt: datetime | None = None
        for a in ai_rows or []:
            if norm_date(a.get("賽日")) != today_hkt:
                continue
            dt_a = _parse_hkt_dt(a.get("更新時間(HKT)", ""))
            if dt_a and (latest_ai_dt is None or dt_a > latest_ai_dt):
                latest_ai_dt = dt_a
        mins_since_ai = ((now_hkt - latest_ai_dt).total_seconds() / 60.0) if latest_ai_dt else None

        if mins_to_r1 is not None and 50 <= mins_to_r1 <= 140 and (mins_since_ai is None or mins_since_ai >= 55):
            return ("weather", f"開跑前決策窗口(距首場{int(mins_to_r1)}分)：更新天氣賠率＋AI補位(鎖定場不覆寫)")
        if mins_to_r1 is not None and -300 <= mins_to_r1 <= -70 and (mins_since_ai is None or mins_since_ai >= 55):
            return ("weather", f"賽中滾動覆盤窗口(開跑後{abs(int(mins_to_r1))}分)：更新天氣賠率賽果＋滾動覆盤")
        return ("weather_light", "輕量模式：僅更新最新天氣、賠率與網頁（免跑AI）")

    if slot == "postrace_day":
        if not is_today_raceday:
            return ("skip", "今日非賽日，跳過日賽賽後入庫")
        if mins_to_r1 is not None and mins_to_r1 > -240:
            return ("skip", f"今日為夜賽(距首場{int(mins_to_r1)}分)，略過日賽賽後入庫")
        return ("postrace", "日賽完場總入庫與全日覆盤")

    if slot == "postrace_night":
        if not is_yesterday_raceday:
            return ("skip", "昨日非賽日，跳過夜賽賽後入庫")
        y_r1_dt = _infer_r1_dt(yesterday_hkt, weather_rows)
        if y_r1_dt is not None and y_r1_dt.hour < 16:
            return ("skip", "昨日為日賽（已於19:45歸檔），略過夜賽賽後入庫")
        return ("postrace", "夜賽完場總入庫與全日覆盤")

    return ("skip", f"未知排程 slot={slot}，略過")

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

SKILL_CANDIDATES = [
    Path(".agents/skills/hkjc-racing-analyst-v6-4/SKILL.md"),
    Path("skills/hkjc-racing-analyst-v6-4/SKILL.md"),
]

AI_SHEET_TITLE = "AI場次分析建議"
POSTMORTEM_SHEET_TITLE = "賽後覆盤與跑道狀態"

AI_HEADERS = [
    "ai_uid",
    "賽日",
    "場次",
    "更新時間(HKT)",
    "出擊判定",
    "判定標籤",
    "場地幾何標籤",
    "步速預判標籤",
    "觸發劇本",
    "建議投注陣式",
    "建議投注組合",
    "彩池數學與實賠檢核",
    "動態PQ開關",
    "核心推演理據",
    "魔鬼代言人自檢",
    "焦點馬定位明細",
    "AI勝率排名明細",
    "最後400米走位推演",
]

POSTMORTEM_HEADERS = [
    "賽日",
    "場次",
    "馬場欄位",
    "掛牌",
    "實測黃金跑線",
    "實測步速傾向",
    "劇本3覆蓋",
    "注碼陣式檢討",
]

OPENROUTER_FREE_MODELS = [
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-31b-it:free",
]

BATCH_SIZE = int(os.getenv("AI_BATCH_SIZE", "2"))
MAX_TOTAL_LLM_SECONDS = int(os.getenv("MAX_TOTAL_LLM_SECONDS", "300"))

FLAGSHIP_LOCK_MARKERS = (
    "【Gemini旗艦鎖定】",
    "Gemini旗艦",
    "旗艦Gemini",
    "Gemini Neon",
    "Gemini Carbon",
    "Gemini Hydrogen",
    "Gemini Pro",
    "Antigravity",
)


def is_flagship_gemini_row(ai_row: dict | None) -> bool:
    """判斷該場次是否已由 Antigravity / 旗艦 Gemini 手動分析鎖定，避免被 OpenRouter 自動覆寫。"""
    if not ai_row:
        return False
    haystack = " ".join(
        str(ai_row.get(k, ""))
        for k in ("判定標籤", "觸發劇本", "核心推演理據", "建議投注陣式")
    )
    return any(m.lower() in haystack.lower() for m in FLAGSHIP_LOCK_MARKERS)


def detect_ai_provider() -> dict:
    """自動偵測已設定的雲端免費 AI 供應商（優先香港免 VPN 的 OpenRouter）。"""
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    custom_model = os.getenv("AI_MODEL", "").strip()
    if or_key:
        models = ([custom_model] if custom_model else []) + [
            m for m in OPENROUTER_FREE_MODELS if m != custom_model
        ]
        return {
            "provider": "openrouter",
            "label": f"OpenRouter 免費雲端模型 ({models[0]})",
            "api_key": or_key,
            "base_url": "https://openrouter.ai/api/v1/chat/completions",
            "models": models,
        }

    oa_key = os.getenv("OPENAI_API_KEY", "").strip()
    oa_url = os.getenv("OPENAI_BASE_URL", "").strip()
    if oa_key and oa_url:
        endpoint = oa_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"
        return {
            "provider": "openai_compat",
            "label": f"OpenAI 相容雲端模型 ({custom_model or 'default'})",
            "api_key": oa_key,
            "base_url": endpoint,
            "models": [custom_model or "@cf/meta/llama-3.3-70b-instruct-fp8-fast"],
        }

    gem_key = os.getenv("GEMINI_API_KEY", "").strip()
    if gem_key:
        g_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
        return {
            "provider": "gemini",
            "label": f"Gemini API ({g_model})",
            "api_key": gem_key,
            "base_url": "https://generativelanguage.googleapis.com/v1beta/models",
            "models": [g_model, "gemini-2.0-flash"],
        }

    return {
        "provider": "quant_only",
        "label": "hkjc_quant.py v6.4 確定性物理引擎（尚未設定 AI API Key）",
        "api_key": "",
        "base_url": "",
        "models": [],
    }


def extract_json_object(raw_text: str) -> dict | None:
    """從各類免費大模型輸出中安全提取 JSON 物件（自動過濾 <think> 推理標籤與 Markdown code fence）。"""
    if not raw_text:
        return None
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", raw_text, flags=re.I).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def call_llm_json(system_instruction: str, user_prompt: str, provider_cfg: dict) -> dict | None:
    """統一呼叫 OpenRouter (:free) / OpenAI 相容 API / Gemini API，回傳解析後的 JSON dict。"""
    prov = provider_cfg["provider"]
    api_key = provider_cfg["api_key"]
    if prov == "quant_only" or not api_key:
        return None

    if prov in ("openrouter", "openai_compat"):
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if prov == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/leumasleung/hkjc-cloud-scraper"
            headers["X-Title"] = "HKJC Cloud Racing Analyst v6.4"

        for model_name in provider_cfg["models"]:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.2,
                "max_tokens": 2400,
            }
            try:
                req_t0 = time.time()
                with requests.post(
                    provider_cfg["base_url"],
                    headers=headers,
                    json=payload,
                    timeout=(10, 25),
                    stream=True,
                ) as resp:
                    status_code = resp.status_code
                    body_chunks = []
                    for b_chunk in resp.iter_content(chunk_size=4096):
                        if (time.time() - req_t0) > 45:
                            raise TimeoutError("單次免費模型排隊超過 45 秒硬上限，自動切換高速備援")
                        if b_chunk:
                            body_chunks.append(b_chunk)
                    raw_body = b"".join(body_chunks).decode("utf-8", errors="replace")

                if status_code == 200:
                    data = json.loads(raw_body)
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    msg = choices[0].get("message") or {}
                    content = str(msg.get("content") or "").strip()
                    parsed = extract_json_object(content)
                    if parsed:
                        print(f"[{prov}] {model_name} 推理成功 ({round(time.time() - req_t0, 1)}s)")
                        return parsed
                    print(f"[{prov}] 模型 {model_name} 回傳內容非有效 JSON，切換備援...")
                    continue
                if status_code == 429:
                    print(f"[{prov}] 模型 {model_name} 速率忙碌 (429)，切換備援...")
                    time.sleep(2)
                    continue
                print(f"[{prov}] 模型 {model_name} 回應 {status_code}: {raw_body[:160]}")
            except Exception as e:
                print(f"[{prov}] {model_name} 跳過 ({e})")
        return None

    if prov == "gemini":
        for model_name in provider_cfg["models"]:
            url = f"{provider_cfg['base_url']}/{model_name}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
            }
            for attempt in range(2):
                try:
                    resp = requests.post(url, params={"key": api_key}, json=payload, timeout=75)
                    if resp.status_code == 200:
                        cands = resp.json().get("candidates") or []
                        if cands:
                            parts = (cands[0].get("content") or {}).get("parts") or []
                            txt = "".join(str(p.get("text", "")) for p in parts)
                            parsed = extract_json_object(txt)
                            if parsed:
                                return parsed
                        break
                    if resp.status_code == 429:
                        time.sleep(10 * (attempt + 1))
                        continue
                    break
                except Exception as e:
                    print(f"[gemini] 呼叫異常 ({model_name}): {e}")
                    time.sleep(3)
    return None


def connect_spreadsheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    sheet_id = (os.getenv("GOOGLE_SHEET_ID") or os.getenv("HKJC_DB_SHEET_ID") or "").strip()
    if not sheet_id:
        raise RuntimeError("缺少環境變數 GOOGLE_SHEET_ID（或 HKJC_DB_SHEET_ID）。")

    if os.getenv("GCP_SA_KEY"):
        creds = service_account.Credentials.from_service_account_info(
            json.loads(os.environ["GCP_SA_KEY"]), scopes=scopes
        )
    elif os.getenv("GOOGLE_APPLICATION_CREDENTIALS") and os.path.isfile(
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    ):
        sa_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
        try:
            creds = service_account.Credentials.from_service_account_file(sa_path, scopes=scopes)
        except ValueError:
            creds, _ = google.auth.default(scopes=scopes)
    else:
        creds, _ = google.auth.default(scopes=scopes)

    gc = gspread.authorize(creds)
    return gc.open_by_key(sheet_id)


def _values_to_records(vals: list) -> list[dict]:
    if not vals or len(vals) < 2:
        return []
    headers = [str(h).strip() for h in vals[0]]
    records = []
    for row in vals[1:]:
        if not any(str(c).strip() for c in row):
            continue
        rec = {
            headers[i]: (str(row[i]).strip() if i < len(row) else "")
            for i in range(len(headers))
            if headers[i]
        }
        records.append(rec)
    return records


def _is_sheets_rate_limit_error(err: Exception) -> bool:
    msg = str(err)
    return "429" in msg or "Quota" in msg or "RATE_LIMIT" in msg


def batch_read_sheets(
    ss,
    sheet_titles: list[str],
    ensure_headers_map: dict[str, list[str]] | None = None,
    retry_wait_base: float = 15.0,
) -> tuple[dict[str, Any], dict[str, list[dict]]]:
    """以單次 worksheets() + 單次 values_batch_get() 批次讀取全量工作表（省 90% 配額），遇 429 自動指數退避重試。"""
    headers_map = ensure_headers_map or {}
    ws_map = {ws.title: ws for ws in ss.worksheets()}
    for title, headers in headers_map.items():
        if title not in ws_map:
            ws = ss.add_worksheet(title=title, rows=500, cols=len(headers))
            ws.update(values=[headers], range_name=f"A1:{rowcol_to_a1(1, len(headers))}")
            ws_map[title] = ws

    to_fetch = [t for t in sheet_titles if t in ws_map]
    result = {t: [] for t in sheet_titles}
    if not to_fetch:
        return ws_map, result

    last_err = None
    for attempt in range(4):
        try:
            resp = ss.values_batch_get(ranges=to_fetch)
            value_ranges = resp.get("valueRanges", [])
            for title, vr in zip(to_fetch, value_ranges):
                vals = vr.get("values", [])
                if not vals and title in headers_map:
                    hdr = headers_map[title]
                    ws_map[title].update(values=[hdr], range_name=f"A1:{rowcol_to_a1(1, len(hdr))}")
                result[title] = _values_to_records(vals)
            return ws_map, result
        except Exception as e:
            last_err = e
            if _is_sheets_rate_limit_error(e) and attempt < 3:
                wait_s = retry_wait_base * (attempt + 1)
                print(f"Google Sheets API 讀取配額暫滿 (429)，等待 {wait_s:.0f} 秒後重試 ({attempt + 1}/4)...")
                if wait_s > 0:
                    time.sleep(wait_s)
                continue
            raise
    raise RuntimeError(f"批次讀取 Google Sheets 失敗：{last_err}")


def read_sheet_records(ss, title: str, ensure_headers: list[str] | None = None) -> tuple[Any, list[dict]]:
    titles = {ws.title: ws for ws in ss.worksheets()}
    if title not in titles:
        if ensure_headers:
            ws = ss.add_worksheet(title=title, rows=500, cols=len(ensure_headers))
            ws.update(values=[ensure_headers], range_name=f"A1:{rowcol_to_a1(1, len(ensure_headers))}")
            return ws, []
        return None, []

    ws = titles[title]
    vals = None
    for attempt in range(4):
        try:
            vals = ws.get_all_values()
            break
        except Exception as e:
            if _is_sheets_rate_limit_error(e) and attempt < 3:
                wait_s = 15 * (attempt + 1)
                print(f"讀取《{title}》遇配額限制 (429)，等待 {wait_s} 秒後重試 ({attempt + 1}/4)...")
                time.sleep(wait_s)
                continue
            raise
    if not vals:
        if ensure_headers:
            ws.update(values=[ensure_headers], range_name=f"A1:{rowcol_to_a1(1, len(ensure_headers))}")
        return ws, []

    return ws, _values_to_records(vals)


def build_race_dossier_dict(q_res: dict, weather_row: dict, odds_row: dict) -> dict:
    """將單場量化精算結果濃縮為高密度結構化字典供 AI 推理。"""
    runners_brief = []
    for x in q_res["ranked_runners"]:
        rc = x["card"]
        prof = x["prof"]
        last2 = [
            f"{r.get('日期','')} {r.get('馬場跑道','')}{r.get('途程','')}m {r.get('班次','')} "
            f"名次:{r.get('名次','')}({r.get('掛牌','')}/*{r.get('場次','')}場) "
            f"檔:{r.get('檔位','')} 實負:{r.get('實際負磅','')} 走位:{r.get('沿途走位','')} "
            f"時間:{r.get('完成時間','')} 末400:{r.get('末400秒數','-')}s(排{r.get('同場末400排名','-')}) "
            f"事件:{str(r.get('競賽事件/備註',''))[:38]}"
            for r in x["runs"][:2]
        ]
        ts = x.get("trip_sim") or {}
        trip_line = (
            f"均末400:{ts.get('avg_last400','-')}s({ts.get('avg_speed_kmh','-')}km/h)｜"
            f"走多路+{ts.get('extra_dist_m','-')}m({ts.get('extra_dist_sec','-')}s)/塞車+{ts.get('traffic_delay_sec','-')}s｜"
            f"塞車風險{ts.get('boxed_in_pct','-')}%｜外疊{ts.get('wide_trip_pct','-')}%｜"
            f"MC勝{ts.get('mc_win_pct','-')}%/前二{ts.get('mc_top2_pct','-')}%/前三{ts.get('mc_top3_pct')}%"
            if ts
            else "-"
        )
        runners_brief.append({
            "馬號": int(x["hno"]),
            "馬名": rc.get("馬名", ""),
            "進口/齡/評分": f"{prof.get('進口類別(PP/PPG)', '')}/{prof.get('出生地/馬齡', '')}/現{prof.get('現時評分', '-')}(初{prof.get('季初評分', '-')})",
            "騎練": f"{rc.get('騎師', '-')} / {prof.get('練馬師', '-')}",
            "實負磅與+-磅": x["wt"]["summary"],
            "檔位(原->實)": f"{x['raw_draw']}->{x['draw']}",
            "配備/操練": f"{x['gear']['raw']}｜快操{rc.get('晨操14日快操', '0')}課｜親試:{rc.get('騎師親試', '-')}",
            "戰績(總/同場同程/好地/泥)": f"{prof.get('本會總賽績','-')}｜同場程:{rc.get('同場同程戰績','-')}｜好:{prof.get('好地戰績','-')}｜泥:{prof.get('泥地戰績','-')}",
            "賠率": f"W:{x['win_odds'] or '未開盤'} P:{x['pla_odds'] or '-'}",
            "走位與物理精算": f"{x['style']['style']}｜400m後{x['pos_400m']}位({x['lane_400']}->{x['lane_fin']}疊)｜末400:{x['adj_last400']}s｜T:{x['t_total']}s｜量化#{x['ai_rank']}({x['ai_win_prob']}%)",
            "2D走位與蒙地卡羅": trip_line,
            "同程時間參考": x["best_time_ref"],
            "亮點": x["highlights"],
            "風險": x["risks"],
            "近2仗": last2,
        })

    qin_matrix = parse_odds_cell_map((odds_row or {}).get("連贏完整矩陣(QIN_ALL)", ""))
    qpl_matrix = parse_odds_cell_map((odds_row or {}).get("位置Q完整矩陣(QPL_ALL)", ""))
    top6 = [x["hno"] for x in q_res["ranked_runners"][:6]]
    pair_odds = {}
    for i in range(len(top6)):
        for j in range(i + 1, len(top6)):
            qv = get_pair_odds(qin_matrix, top6[i], top6[j])
            pqv = get_pair_odds(qpl_matrix, top6[i], top6[j])
            a, b = sorted((int(top6[i]), int(top6[j])))
            if qv or pqv:
                pair_odds[f"{a}-{b}"] = f"Q:{qv or '-'}/PQ:{pqv or '-'}"

    return {
        "場次": q_res["race_no"],
        "條件": f"{q_res['course_label']} {q_res['distance']}m {q_res['race_class']} ({q_res['going']})",
        "幾何": q_res["geometry"]["geometry_tag"],
        "風勢": q_res["wind_env"]["wind_str"],
        "標準秒數(完賽/末400)": f"{q_res['std_sec']}s / {q_res['std_400']}s",
        "初出馬數": q_res["debutant_cnt"],
        "賠率更新時間": (odds_row or {}).get("擷取時間(HKT)") or (odds_row or {}).get("更新時間") or "未標註",
        "單騎放頭警訊": (
            "是（全場領放<=1匹且跟前<=2匹，嚴防前領偷襲）"
            if q_res.get("lone_speed_mode")
            else "否"
        ),
        "場中覆盤": q_res["bias_state"],
        "前3熱門": (odds_row or {}).get("前3熱門(獨贏)", "未開盤"),
        "落飛異動": q_res["steam_raw"],
        "前6互串實賠": pair_odds,
        "量化預判": {
            "步速": q_res["pace_tag"],
            "檔位自檢": q_res["draw_check_note"],
            "實賠評估": q_res["pool_eval"],
            "量化Top3": [int(x["hno"]) for x in q_res["top3_picks"]],
            "2D走位與蒙地卡羅摘要": q_res.get("mc_summary") or {},
        },
        "出賽馬": runners_brief,
    }


def build_micro_pool_math(
    bet_combo: str,
    qin_matrix: dict,
    qpl_matrix: dict,
    win_by_hno: dict[int, float],
    valid_hnos: set[int],
) -> str:
    """依 MICRO 實際 bet_combo 各注逐條核實 Q / PQ / W 實賠，避免把未下注的第三條互串組混入均價。"""
    legs = [seg.strip() for seg in re.split(r"[＋+]", str(bet_combo or "")) if seg.strip()]
    leg_items: list[tuple[str, float]] = []

    for leg in legs:
        upper = leg.upper()
        if "PQ" in upper or "位置Q" in leg or "位置連贏" in leg:
            pool_type = "PQ"
        elif ("獨贏" in leg or re.search(r"\b(WIN|W)\b", upper)) and not ("Q" in upper or "連贏" in leg):
            pool_type = "W"
        else:
            pool_type = "Q"

        raw_hnos = [int(x) for x in re.findall(r"(\d{1,2})\s*號", leg)]
        nums: list[int] = []
        for n in raw_hnos:
            if n in valid_hnos and n not in nums:
                nums.append(n)

        stripped = re.sub(r"\([^)]*\)|（[^）]*）", " ", leg)
        stripped = re.sub(r"\d+(?:\.\d+)?\s*倍", " ", stripped)
        stripped = re.sub(r"\d+\s*注", " ", stripped)

        if pool_type in ("Q", "PQ") and len(nums) < 2:
            for m_a, m_b in re.findall(r"(\d{1,2})\s*[-－—/]\s*(\d{1,2})", stripped):
                a_i, b_i = int(m_a), int(m_b)
                if a_i in valid_hnos and b_i in valid_hnos and a_i != b_i:
                    nums = [a_i, b_i]
                    break
        elif pool_type == "W" and not nums:
            for m_n in re.findall(r"(?<!\d)(\d{1,2})(?!\d)", stripped):
                n_i = int(m_n)
                if n_i in valid_hnos:
                    nums = [n_i]
                    break

        if pool_type == "Q" and len(nums) >= 2:
            a, b = sorted((nums[0], nums[1]))
            val = get_pair_odds(qin_matrix, a, b)
            if val:
                leg_items.append((f"{a}-{b} Q", float(val)))
        elif pool_type == "PQ" and len(nums) >= 2:
            a, b = sorted((nums[0], nums[1]))
            val = get_pair_odds(qpl_matrix, a, b)
            if val:
                leg_items.append((f"{a}-{b} PQ", float(val)))
        elif pool_type == "W" and len(nums) >= 1:
            val = win_by_hno.get(nums[0])
            if val:
                leg_items.append((f"{nums[0]}號W", float(val)))

    if not leg_items:
        return ""
    avg_v = round(sum(v for _, v in leg_items) / len(leg_items), 1)
    min_v = min(v for _, v in leg_items)
    txt = " / ".join(f"{lbl}({v}倍)" for lbl, v in leg_items)
    return f"雲端實賠核實（實際{len(leg_items)}注）：{txt}｜均價 {avg_v} 倍(最低 {min_v} 倍)"


def assemble_18col_row(
    q_res: dict,
    ai_json: dict | None,
    odds_row: dict,
    now_str: str,
    is_flagship_gemini: bool = False,
) -> list[str]:
    """結合雲端 AI 推理 JSON 與 hkjc_quant 彩池數學/100%勝率守門員，組裝絕對合規的 18 欄紀錄。"""
    rno = q_res["race_no"]
    t_date = q_res["target_date"]
    yyyymmdd = t_date.replace("/", "").replace("-", "")
    ai_uid = f"{yyyymmdd}_R{rno}"

    valid_hnos = {int(x["hno"]) for x in q_res["ranked_runners"]}
    name_by_hno = {int(x["hno"]): str(x["card"].get("馬名", "")) for x in q_res["ranked_runners"]}
    qin_matrix = parse_odds_cell_map((odds_row or {}).get("連贏完整矩陣(QIN_ALL)", ""))
    qpl_matrix = parse_odds_cell_map((odds_row or {}).get("位置Q完整矩陣(QPL_ALL)", ""))

    pe = q_res["pool_eval"]
    bias = q_res["bias_state"]
    default_script = (
        f"劇本3場中覆蓋({bias['confidence']}{bias['source_race']})"
        if bias["active"]
        else ("劇本4泥地望空免食泥" if q_res["geometry"]["venue_type"] == "ST_AWT" else "劇本2幾何走位×步速錯配")
    )

    if not ai_json or not isinstance(ai_json, dict):
        top3 = q_res["top3_picks"]
        ts0 = top3[0].get("trip_sim") or {}
        ts1 = top3[1].get("trip_sim") or {}
        ts2 = top3[2].get("trip_sim") or {}
        mc_sum = q_res.get("mc_summary") or {}
        t0_note = (
            f"均末400 {ts0['avg_last400']}s，塞車風險{ts0['boxed_in_pct']:.0f}%/蝕{ts0['trip_loss_sec']:.2f}s，"
            if ts0
            else ""
        )
        t1_note = f"均末{ts1['avg_last400']}s·塞{ts1['boxed_in_pct']:.0f}%，" if ts1 else ""
        t2_note = f"均末{ts2['avg_last400']}s·塞{ts2['boxed_in_pct']:.0f}%，" if ts2 else ""
        reasons = [
            f"① 場地與步速：{q_res['geometry']['geometry_tag']}（{q_res['going']}），{q_res['pace_tag']}，風勢：{q_res['wind_env']['wind_str']}。",
            f"② 核心首選：{top3[0]['hno']}號{top3[0]['card'].get('馬名')}（{top3[0]['draw']}檔，{top3[0]['wt']['summary']}），"
            f"預期{top3[0]['tactic']}，{t0_note}物理末段 {top3[0]['adj_last400']}s 全場最優（勝率 {top3[0]['ai_win_prob']}%）。",
            f"③ 配腳呼應：{top3[1]['hno']}號{top3[1]['card'].get('馬名')}（{top3[1]['draw']}檔，{t1_note}{'、'.join(top3[1]['highlights'][:2]) or top3[1]['tactic']}）"
            f"與 {top3[2]['hno']}號{top3[2]['card'].get('馬名')}（{top3[2]['draw']}檔，{t2_note}{'、'.join(top3[2]['highlights'][:2]) or top3[2]['tactic']}）。",
            f"④ {q_res['draw_check_note']}",
        ]
        fav_warn = (
            f"2D模擬警示高危熱門 {mc_sum['dangerous_fav']}"
            if mc_sum.get("dangerous_fav")
            else f"留意市場熱門 {(odds_row or {}).get('前3熱門(獨贏)', '前領馬')} 若順放無壓力可構成威脅"
        )
        risk_list = "、".join(mc_sum.get("top_traffic_risks") or [])
        da_str = (
            f"① 熱門/外檔威脅點：{fav_warn} || "
            f"② 最大翻車劇本：若臨場步速與預期相反或直路前車減速牆塞車未能望空"
            + (f"（高風險：{risk_list}）" if risk_list else "")
            + "，後追馬可能姍姍來遲。"
        )
        focus_chunks = []
        for idx, x in enumerate(top3):
            tag = "核心首選膽" if idx == 0 else ("主力配腳" if idx == 1 else "價值第三選")
            note = "、".join(x["highlights"][:2]) or x["tactic"]
            focus_chunks.append(f"{x['hno']}:{tag}:{note[:28]}")
        for x in q_res["ranked_runners"][3:]:
            if x["win_odds"] and x["win_odds"] <= 4.5:
                r_note = "、".join(x["risks"][:2]) or "賠率偏熱值搏率低"
                focus_chunks.append(f"{x['hno']}:偏熱防範:{r_note[:28]}")
                break

        return [
            ai_uid,
            t_date,
            str(rno),
            now_str,
            pe["status"],
            pe["status_label"],
            q_res["geometry"]["geometry_tag"],
            q_res["pace_tag"],
            default_script,
            pe["bet_mode"],
            pe["bet_combo"],
            pe["pool_math"],
            pe["pq_switch"],
            " || ".join(reasons),
            da_str,
            " || ".join(focus_chunks),
            q_res["q_col_str"],
            q_res["r_col_str"],
        ]

    status = str(ai_json.get("status", pe["status"])).upper().strip()
    if status not in ("ACTION", "MICRO", "PASS"):
        status = pe["status"]
    if q_res["debutant_cnt"] >= 4:
        status = "PASS"
    if not is_flagship_gemini and pe["status"] == "PASS":
        if any(k in pe["status_label"] for k in ("黑盒", "高塞車", "雙熱過熱", "極端壓盤")):
            status = "PASS"

    picked_nums = [
        int(n) for n in ai_json.get("core_horse_numbers", [])
        if str(n).isdigit() and int(n) in valid_hnos
    ]
    dedup_picks = []
    for n in picked_nums:
        if n not in dedup_picks:
            dedup_picks.append(n)
    if len(dedup_picks) < 2:
        dedup_picks = [int(x["hno"]) for x in q_res["top3_picks"]]

    if status == "PASS":
        status_label = str(ai_json.get("status_label") or pe["status_label"])
        if not status_label.startswith("🔴"):
            status_label = f"🔴 {status_label}"
        bet_mode = "完全忍手不下注 (PASS)"
        bet_combo = str(ai_json.get("bet_combo") or pe["bet_combo"])
        pool_math = str(ai_json.get("pool_math") or pe["pool_math"])
        pq_switch = "關閉"
    else:
        p3 = dedup_picks[:3]
        real_qs = []
        for i in range(len(p3)):
            for j in range(i + 1, len(p3)):
                a, b = sorted((p3[i], p3[j]))
                qv = get_pair_odds(qin_matrix, a, b)
                if qv:
                    real_qs.append((f"{a}-{b}", qv))

        runner_by_no = {int(x["hno"]): x for x in q_res["ranked_runners"]}
        if real_qs and status == "ACTION":
            avg_q = round(sum(v for _, v in real_qs) / len(real_qs), 1)
            min_q = min(v for _, v in real_qs)
            if avg_q < 8.5 or min_q < 5.0:
                hot_key = min(real_qs, key=lambda kv: kv[1])[0]
                hot_set = {int(s) for s in hot_key.split("-")}
                other_legs = [runner_by_no[n] for n in p3 if n not in hot_set and n in runner_by_no]
                weak_cold = bool(
                    min_q < 5.0
                    and other_legs
                    and all(
                        ((x.get("trip_sim") or {}).get("mc_top2_pct", 0.0) < 12.0) and not x.get("is_steamer")
                        for x in other_legs
                    )
                )
                if weak_cold and not is_flagship_gemini:
                    status = "PASS"
                else:
                    status = "MICRO"

        icon = "🟢" if status == "ACTION" else ("🟡" if status == "MICRO" else "🔴")
        raw_lbl = str(ai_json.get("status_label") or pe["status_label"]).lstrip("🟢🟡🔴 ").strip()
        status_label = f"{icon} {raw_lbl}"
        if status == "PASS":
            bet_mode = "完全忍手不下注 (PASS)"
            bet_combo = f"PASS（核心雙熱過熱且冷腳缺乏MC/落飛支撐，嚴守忍手）"
            pool_math = f"實賠檢核：{' / '.join(f'{k}({v}倍)' for k, v in real_qs)}｜最低注 <5.0 倍且冷腳無值搏邊際"
            pq_switch = "關閉"
        elif status == "ACTION":
            ordered_p3 = sorted(p3)
            horses_txt = " 、 ".join(f"{n}號{name_by_hno.get(n, '')}" for n in ordered_p3)
            legs_inline = " / ".join(f"{k} Q {v}倍" for k, v in real_qs)
            bet_combo = (
                f"3馬複式互串連贏Q（共3注）：{horses_txt}"
                + (f" ｜ {legs_inline}" if legs_inline else "")
            )
            bet_mode = str(ai_json.get("bet_mode") or "3馬複式互串連贏Q (共3注)")
            if "互串" not in bet_mode:
                bet_mode = f"3馬複式互串連贏Q ({bet_mode})"
        else:
            # MICRO 模式：若 AI 未明確給出 '＋' 分隔的 1~2 注具體注碼，優先採用量化彩池精算的 1~2 注 Q/PQ/WIN 結構
            raw_ai_combo = str(ai_json.get("bet_combo") or "").strip()
            if "＋" in raw_ai_combo or "位置" in raw_ai_combo or "獨贏" in raw_ai_combo or "WIN" in raw_ai_combo.upper():
                bet_combo = raw_ai_combo
                bet_mode = str(ai_json.get("bet_mode") or pe["bet_mode"])
            elif pe["status"] == "MICRO":
                bet_combo = pe["bet_combo"]
                bet_mode = pe["bet_mode"]
            else:
                # 由 AI 挑選的前 2~3 駒組建 1~2 注甜區 Q 或 PQ
                micro_legs = []
                for k, v in sorted(real_qs, key=lambda kv: kv[1])[:2]:
                    a_s, b_s = k.split("-")
                    micro_legs.append(
                        f"連贏Q {a_s}號{name_by_hno.get(int(a_s), '')} - {b_s}號{name_by_hno.get(int(b_s), '')} (實賠 {v} 倍)"
                    )
                bet_combo = " ＋ ".join(micro_legs) if micro_legs else pe["bet_combo"]
                bet_mode = f"精選價值連贏Q (小注{len(micro_legs) or 1}注)"

        if status == "MICRO":
            win_by_hno = {
                int(x["hno"]): float(x["win_odds"])
                for x in q_res["ranked_runners"]
                if x.get("win_odds")
            }
            micro_pm = build_micro_pool_math(bet_combo, qin_matrix, qpl_matrix, win_by_hno, valid_hnos)
            pool_math = micro_pm or str(ai_json.get("pool_math") or pe["pool_math"])
        elif real_qs:
            avg_q = round(sum(v for _, v in real_qs) / len(real_qs), 1)
            min_q = min(v for _, v in real_qs)
            q_txt = " / ".join(f"{k}({v}倍)" for k, v in real_qs)
            pool_math = f"雲端實賠核實：{q_txt}｜均價 {avg_q} 倍(最低 {min_q} 倍)"
        else:
            pool_math = str(ai_json.get("pool_math") or pe["pool_math"])
        pq_switch = str(ai_json.get("pq_switch") or pe["pq_switch"])

    reasons_in = ai_json.get("core_reasons") or []
    if isinstance(reasons_in, str):
        reasons_list = [x.strip() for x in reasons_in.split("||") if x.strip()]
    elif isinstance(reasons_in, list):
        reasons_list = [str(x).strip() for x in reasons_in if str(x).strip()]
    else:
        reasons_list = []

    if not any("檔位" in r and "自檢" in r for r in reasons_list):
        reasons_list.append(q_res["draw_check_note"])

    da1 = str(ai_json.get("da_fav_solid") or "① 熱門/反方威脅：大熱門具備基本級數與走位優勢，不可完全忽視。").strip()
    da2 = str(ai_json.get("da_upset_risk") or "② 最大翻車劇本：若早段步速突變或直路受困遲望空，可能影響末段衝刺名次。").strip()
    if not da1.startswith("①"):
        da1 = f"① {da1}"
    if not da2.startswith("②"):
        da2 = f"② {da2}"

    focus_in = ai_json.get("focus_horses") or []
    focus_chunks = []
    if isinstance(focus_in, list):
        for item in focus_in:
            if isinstance(item, dict):
                h = safe_int(item.get("horse_no"))
                if h in valid_hnos:
                    tag = str(item.get("tag", "焦點馬")).replace(":", "")[:11]
                    note = str(item.get("note", "")).replace("||", " ")[:40]
                    focus_chunks.append(f"{h}:{tag}:{note}")
            elif isinstance(item, str) and ":" in item:
                focus_chunks.append(item.strip())
    if not focus_chunks:
        for idx, n in enumerate(dedup_picks[:3]):
            lbl = "核心首選" if idx == 0 else "主力配腳"
            focus_chunks.append(f"{n}:{lbl}:{name_by_hno.get(n, '')}")

    geom_tag = str(ai_json.get("geometry_tag") or q_res["geometry"]["geometry_tag"])
    pace_tag = str(ai_json.get("pace_tag") or q_res["pace_tag"])
    script_tag = str(ai_json.get("script_tag") or default_script)
    if is_flagship_gemini:
        if "gemini" not in status_label.lower() and "旗艦" not in status_label:
            status_label = f"{status_label} (Gemini旗艦)"
        if "【Gemini旗艦鎖定】" not in script_tag:
            script_tag = f"{script_tag} 【Gemini旗艦鎖定】".strip()

    # 將 Q 欄勝率排名與 R 欄 400m 衝線順序同步對齊 AI 的 win_ranking / core_horse_numbers，確保模擬器動畫與推介完全一致
    q_col_final = q_res["q_col_str"]
    r_col_final = q_res["r_col_str"]
    custom_order: list[int] = []
    prob_overrides: dict[int, float] = {}
    if isinstance(ai_json.get("win_ranking"), list):
        for it in ai_json["win_ranking"]:
            if isinstance(it, dict):
                h_n = safe_int(it.get("no") or it.get("horse_no"))
                if h_n in valid_hnos and h_n not in custom_order:
                    custom_order.append(h_n)
                    try:
                        pv = float(str(it.get("prob", "")).replace("%", "").strip())
                        if pv > 0:
                            prob_overrides[h_n] = pv
                    except ValueError:
                        pass
    for n in dedup_picks:
        if n in valid_hnos and n not in custom_order:
            custom_order.append(n)

    if custom_order:
        runner_by_hno = {int(x["hno"]): dict(x) for x in q_res["ranked_runners"]}
        rest_hnos = [int(x["hno"]) for x in q_res["ranked_runners"] if int(x["hno"]) not in custom_order]
        full_hnos = custom_order + rest_hnos

        raw_weights = []
        for idx_ord, h_n in enumerate(full_hnos):
            if h_n in prob_overrides:
                raw_weights.append(prob_overrides[h_n])
            else:
                orig_p = float(runner_by_hno[h_n]["ai_win_prob"])
                if idx_ord == 0:
                    raw_weights.append(max(orig_p, 24.0))
                elif idx_ord == 1:
                    raw_weights.append(max(orig_p, 18.0))
                elif idx_ord == 2:
                    raw_weights.append(max(orig_p, 13.5))
                else:
                    raw_weights.append(max(0.8, orig_p))

        # 確保名次遞減且總和嚴格等於 100.0%
        for i in range(1, len(raw_weights)):
            if raw_weights[i] >= raw_weights[i - 1]:
                raw_weights[i] = max(0.5, round(raw_weights[i - 1] - 0.4, 2))
        w_sum = sum(raw_weights) or 1.0
        norm_pcts = [round((w / w_sum) * 100.0, 1) for w in raw_weights]
        norm_pcts[0] = round(max(1.0, norm_pcts[0] + round(100.0 - sum(norm_pcts), 1)), 1)

        q_parts = []
        r_parts = []
        top_pct = max(1.0, norm_pcts[0])
        top_t = runner_by_hno[full_hnos[0]]["t_total"]
        prev_margin = 0.0
        for rk_idx, (h_n, pct) in enumerate(zip(full_hnos, norm_pcts), start=1):
            xr = runner_by_hno[h_n]
            if rk_idx == 1:
                margin = 0.0
            else:
                prob_gap_s = max(0.02, 0.24 * math.log(max(1.0, top_pct / max(0.5, pct))))
                phys_gap_s = max(0.0, min(1.2, xr["t_total"] - top_t))
                blended_l = round((0.55 * prob_gap_s + 0.45 * phys_gap_s) / 0.16, 1)
                margin = round(max(prev_margin + 0.1, min(prev_margin + 1.8, blended_l)), 1)
            prev_margin = margin
            q_parts.append(f"{h_n}:{rk_idx}:{pct:.1f}%")
            r_parts.append(
                f"{h_n}:{xr['pos_400m']}:{xr['lane_400']}:{xr['lane_fin']}:{xr['adj_last400']}:"
                f"{rk_idx}:{margin}:{xr['tactic']}"
            )
        q_col_final = " || ".join(q_parts)
        r_col_final = " || ".join(r_parts)

    return [
        ai_uid,
        t_date,
        str(rno),
        now_str,
        status,
        status_label,
        geom_tag,
        pace_tag,
        script_tag,
        bet_mode,
        bet_combo,
        pool_math,
        pq_switch,
        " || ".join(reasons_list),
        f"{da1} || {da2}",
        " || ".join(focus_chunks),
        q_col_final,
        r_col_final,
    ]


def upsert_composite_sheet(ws, headers: list[str], key_indices: tuple[int, ...], new_rows: list[list[str]]):
    if not new_rows:
        return
    all_vals = ws.get_all_values()
    width = len(headers)
    existing_rows: list[list[str]] = []
    idx_map: dict[tuple[str, ...], int] = {}

    for r in all_vals[1:]:
        if not any(str(c).strip() for c in r):
            continue
        padded = [str(r[i]).strip() if i < len(r) else "" for i in range(width)]
        k = tuple(norm_date(padded[i]) if headers[i] == "賽日" else padded[i] for i in key_indices)
        if all(k):
            if k in idx_map:
                existing_rows[idx_map[k]] = padded
            else:
                idx_map[k] = len(existing_rows)
                existing_rows.append(padded)
        else:
            existing_rows.append(padded)

    for r in new_rows:
        padded = [str(r[i]).strip() if i < len(r) else "" for i in range(width)]
        k = tuple(norm_date(padded[i]) if headers[i] == "賽日" else padded[i] for i in key_indices)
        if k in idx_map:
            existing_rows[idx_map[k]] = padded
        else:
            idx_map[k] = len(existing_rows)
            existing_rows.append(padded)

    def sort_key(row: list[str]):
        dt = norm_date(row[1]) if headers[0] == "ai_uid" else norm_date(row[0])
        r_str = row[2] if headers[0] == "ai_uid" else row[1]
        nums = [int(x) for x in re.findall(r"\d+", r_str)]
        r_num = nums[-1] if nums else 99
        inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
        return (inv_dt, r_num)

    existing_rows.sort(key=sort_key)
    out = [headers] + existing_rows
    if ws.row_count < len(out) or ws.col_count < width:
        ws.resize(rows=max(ws.row_count, len(out) + 100), cols=max(ws.col_count, width))
    ws.update(values=out, range_name=f"A1:{rowcol_to_a1(len(out), width)}")
    if ws.row_count > len(out):
        ws.batch_clear([f"A{len(out)+1}:{rowcol_to_a1(ws.row_count, width)}"])


def write_step_summary(lines: list[str]):
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            pass


def merge_postmortem_llm_row(pm_quant: dict, pm_ai: dict | None) -> list[str]:
    """鎖定量化引擎產出的場中覆盤結構化欄位（0..6 欄：草地/泥地隔離與置信度格式），僅允許 LLM 潤飾第 8 欄 bet_review。"""
    row = list(pm_quant["sheet_row_8col"])
    if isinstance(pm_ai, dict):
        br = str(pm_ai.get("bet_review") or "").strip()
        if br:
            row[7] = br
    return row


def main():
    parser = argparse.ArgumentParser(description="HKJC v6.4 全雲端 AI 自動分析與場中滾動覆盤")
    parser.add_argument("--date", default=os.getenv("RACE_DATE", ""), help="指定賽日 (YYYY/MM/DD)")
    parser.add_argument("--races", default=os.getenv("TARGET_RACES", ""), help="指定場次，如 '1-4' 或 '5,6'")
    parser.add_argument("--force", action="store_true", help="強制重算未完賽場次（忽略異動節流，但仍不覆寫旗艦 Gemini 鎖定場次）")
    parser.add_argument("--overwrite-gemini", action="store_true", help="極端情況用：允許 OpenRouter 覆寫已被旗艦 Gemini 鎖定之場次")
    parser.add_argument("--include-finished", action="store_true", help="允許重算已完賽場次（僅供回測）")
    parser.add_argument("--dry-run", action="store_true", help="只預覽分析結果，不寫回 Google Sheets")
    parser.add_argument("--check-raceday", action="store_true", help="快速檢查今日 HKT 是否為活躍賽日 (輸出 yes/no)")
    parser.add_argument("--resolve-schedule", default="", help="依排程 slot 動態回傳執行模式 (prerace/weather/weather_light/postrace/skip)")
    parser.add_argument("--import-gemini", action="store_true", help="匯入手機 Gemini App JSON 寫回 Google Sheets")
    args = parser.parse_args()

    if args.resolve_schedule:
        slot = args.resolve_schedule.strip()
        now_hkt = datetime.now(HKT)
        try:
            ss_chk = connect_spreadsheet()
            ws_avail = {ws.title for ws in ss_chk.worksheets()}
            ranges_chk = []
            if "當日排位與晨操" in ws_avail:
                ranges_chk.append("當日排位與晨操!B2:B80")
            if "天氣與跑道監測" in ws_avail:
                ranges_chk.append("天氣與跑道監測")
            if AI_SHEET_TITLE in ws_avail:
                ranges_chk.append(AI_SHEET_TITLE)
            card_dates, w_rows_chk, ai_rows_chk = [], [], []
            if ranges_chk:
                resp_chk = ss_chk.values_batch_get(ranges=ranges_chk)
                vrs = resp_chk.get("valueRanges", [])
                for rng_lbl, vr in zip(ranges_chk, vrs):
                    vals_r = vr.get("values", [])
                    if rng_lbl == "當日排位與晨操!B2:B80":
                        card_dates = [str(row[0]).strip() for row in vals_r if row and str(row[0]).strip()]
                    elif rng_lbl == "天氣與跑道監測":
                        w_rows_chk = _values_to_records(vals_r)
                    elif rng_lbl == AI_SHEET_TITLE:
                        ai_rows_chk = _values_to_records(vals_r)
            mode_out, reason = resolve_schedule_decision(slot, now_hkt, card_dates, w_rows_chk, ai_rows_chk)
            print(f"[智能排程] slot={slot} | {now_hkt.strftime('%Y-%m-%d %H:%M HKT')} -> {mode_out} ({reason})", file=sys.stderr)
            print(mode_out)
        except Exception as e:
            fallback = "prerace" if slot.startswith("prerace") else ("weather_light" if slot == "poll" else "skip")
            print(f"[智能排程] 讀取狀態異常，採安全模式 {fallback}: {e}", file=sys.stderr)
            print(fallback)
        return

    if args.check_raceday:
        today_hkt = datetime.now(HKT).strftime("%Y/%m/%d")
        try:
            ss_chk = connect_spreadsheet()
            vals = ss_chk.worksheet("當日排位與晨操").col_values(2)[1:60]
            print("yes" if any(norm_date(v) == today_hkt for v in vals) else "no")
        except Exception:
            print("yes")
        return

    provider_cfg = detect_ai_provider()
    has_llm = provider_cfg["provider"] != "quant_only"
    print(f"[AI 引擎路由] 已啟用：{provider_cfg['label']}")
    skill_text = ""
    for sp in SKILL_CANDIDATES:
        if sp.exists():
            skill_text = sp.read_text(encoding="utf-8")
            break

    ss = connect_spreadsheet()
    ws_map, all_sheets = batch_read_sheets(
        ss,
        [
            "當日排位與晨操",
            "馬匹檔案",
            "歷季賽績庫",
            "試閘明細庫",
            "天氣與跑道監測",
            "賠率走勢與彩池快照",
            "跑道標準與紀錄時間",
            POSTMORTEM_SHEET_TITLE,
            AI_SHEET_TITLE,
        ],
        ensure_headers_map={
            POSTMORTEM_SHEET_TITLE: POSTMORTEM_HEADERS,
            AI_SHEET_TITLE: AI_HEADERS,
        },
    )
    card_rows = all_sheets["當日排位與晨操"]
    horse_list = all_sheets["馬匹檔案"]
    all_runs = all_sheets["歷季賽績庫"]
    all_trials = all_sheets["試閘明細庫"]
    weather_rows = all_sheets["天氣與跑道監測"]
    odds_rows = all_sheets["賠率走勢與彩池快照"]
    std_rows = all_sheets["跑道標準與紀錄時間"]
    ws_post, post_rows = ws_map.get(POSTMORTEM_SHEET_TITLE), all_sheets[POSTMORTEM_SHEET_TITLE]
    ws_ai, ai_rows = ws_map.get(AI_SHEET_TITLE), all_sheets[AI_SHEET_TITLE]

    print(
        f"[全量讀取確認] 排位:{len(card_rows)}｜馬匹:{len(horse_list)}｜往績:{len(all_runs)}｜"
        f"試閘:{len(all_trials)}｜天氣:{len(weather_rows)}｜賠率:{len(odds_rows)}｜標準時間:{len(std_rows)}"
    )
    if not card_rows:
        print("《當日排位與晨操》無資料，略過 AI 分析。")
        return

    all_dates = sorted({norm_date(r.get("賽日")) for r in card_rows if norm_date(r.get("賽日"))})
    if not all_dates:
        raise RuntimeError("無法從《當日排位與晨操》解析有效賽日。")
    target_date = norm_date(args.date) if args.date.strip() else all_dates[-1]

    today_cards = [r for r in card_rows if norm_date(r.get("賽日")) == target_date]
    if not today_cards:
        print(f"找不到賽日 {target_date} 的排位資料，略過。")
        return

    horse_map = {str(r.get("horse_id", "")).strip(): r for r in horse_list if r.get("horse_id")}
    runs_by_hid: dict[str, list[dict]] = {}
    for r in filter_records_before_date(all_runs, target_date, ("日期",)):
        hid = str(r.get("horse_id", "")).strip()
        if hid:
            runs_by_hid.setdefault(hid, []).append(r)

    trials_by_hid: dict[str, list[dict]] = {}
    for t in filter_records_before_date(all_trials, target_date, ("試閘日期", "日期")):
        hid = str(t.get("horse_id", "")).strip()
        if hid:
            trials_by_hid.setdefault(hid, []).append(t)

    std_lookup = compute_empirical_standards(std_rows, all_runs, before_date=target_date)

    day_weather = sorted(
        [w for w in weather_rows if norm_date(w.get("賽日")) == target_date],
        key=lambda x: str(x.get("擷取時間(HKT)", "")),
        reverse=True,
    )
    w_latest = day_weather[0] if day_weather else {}

    latest_odds_by_race: dict[int, dict] = {}
    for o in odds_rows:
        if norm_date(o.get("賽日")) != target_date:
            continue
        rno = safe_int(o.get("場次"))
        if not rno:
            continue
        ts = str(o.get("擷取時間(HKT)", ""))
        is_open_only = str(o.get("odds_uid", "")).endswith("_OPEN")
        prev = latest_odds_by_race.get(rno)
        if not prev:
            latest_odds_by_race[rno] = o
        else:
            prev_open = str(prev.get("odds_uid", "")).endswith("_OPEN")
            if (prev_open and not is_open_only) or (ts >= str(prev.get("擷取時間(HKT)", "")) and not is_open_only):
                latest_odds_by_race[rno] = o

    manual_raw = os.getenv("MANUAL_GEMINI_JSON", "").strip()
    is_manual_import = bool(args.import_gemini or manual_raw)

    # ==========================================
    # Phase 1: 自動場中滾動覆盤 / 賽後總覆盤（旗艦 import_gemini 快速通道跳過以免拖慢鎖單）
    # ==========================================
    pm_quant = (
        None
        if is_manual_import
        else analyze_inday_postmortem_quant(target_date, today_cards, all_runs, std_lookup, w_latest)
    )
    new_bias_triggered = False
    if pm_quant and not is_manual_import:
        existing_scopes = {
            str(p.get("場次", "")).strip()
            for p in post_rows
            if norm_date(p.get("賽日")) == target_date
        }
        if args.force or pm_quant["scope_label"] not in existing_scopes:
            pm_row = pm_quant["sheet_row_8col"]
            if has_llm:
                pm_prompt = (
                    "請根據以下當日已完賽場次的官方統計數據，依 v6.4 場中滾動覆盤規範只輸出純 JSON 物件。\n"
                    "注意：黃金跑線、步速傾向與置信度覆蓋欄位已由量化引擎鎖定（確保草地/泥地隔離格式不變），你只需撰寫精簡的投注與失誤覆盤評語。\n"
                    f"{json.dumps(pm_quant, ensure_ascii=False, indent=2)}\n\n"
                    'JSON 格式：{"bet_review": "..."}'
                )
                pm_ai = call_llm_json(skill_text, pm_prompt, provider_cfg)
                pm_row = merge_postmortem_llm_row(pm_quant, pm_ai)
                time.sleep(3.0)

            print(f"[場中滾動覆盤] {target_date} {pm_row[1]} -> {pm_row[6]}")
            if not args.dry_run and ws_post:
                upsert_composite_sheet(ws_post, POSTMORTEM_HEADERS, (0, 1), [pm_row])
                _, post_rows = read_sheet_records(ss, POSTMORTEM_SHEET_TITLE)
                new_bias_triggered = pm_quant["confidence"] in ("🟡", "🔴")

    # ==========================================
    # Phase 2: 篩選待分析場次並以多場打包 (Batching) 節省免費 API 次數
    # ==========================================
    completed_rnos = set(pm_quant["done_rnos"]) if pm_quant else set()
    target_ymd = target_date.replace("/", "-")
    brand_to_rno = {str(c.get("烙號", "")).strip(): safe_int(c.get("場次")) for c in today_cards}
    for r in all_runs:
        if norm_date(r.get("日期")) == target_date or str(r.get("日期", "")).strip() == target_ymd:
            rn = brand_to_rno.get(str(r.get("烙號", "")).strip())
            if rn and safe_int(re.sub(r"[^\d]", "", str(r.get("名次", "")))):
                completed_rnos.add(rn)

    all_race_nos = sorted({safe_int(c.get("場次")) for c in today_cards if safe_int(c.get("場次"))})
    if args.races.strip():
        wanted: set[int] = set()
        for part in args.races.split(","):
            p = part.strip()
            if "-" in p:
                a, b = p.split("-", 1)
                if a.isdigit() and b.isdigit():
                    wanted.update(range(int(a), int(b) + 1))
            elif p.isdigit():
                wanted.add(int(p))
        target_race_nos = [r for r in all_race_nos if r in wanted]
    else:
        target_race_nos = all_race_nos

    # 若由手機 GitHub Actions 傳入 MANUAL_GEMINI_JSON，直接寫入旗艦 Gemini 推演（免呼叫 OpenRouter）
    if is_manual_import:
        parsed_manual = extract_json_object(manual_raw)
        if not parsed_manual:
            raise RuntimeError("無法從 manual_gemini_json 解析出有效 JSON，請確認貼上內容包含 JSON 區塊。")
        races_obj = parsed_manual.get("races") if isinstance(parsed_manual.get("races"), dict) else parsed_manual
        manual_map: dict[int, dict] = {}
        if "status" in races_obj or "core_horse_numbers" in races_obj:
            rn_single = safe_int(races_obj.get("race_no")) or (target_race_nos[0] if target_race_nos else 1)
            manual_map[rn_single] = races_obj
        else:
            for k, v in races_obj.items():
                rn_k = safe_int(re.sub(r"[^\d]", "", str(k)))
                if rn_k and isinstance(v, dict):
                    manual_map[rn_k] = v

        now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M")
        imp_rows: list[list[str]] = []
        for rn_k, ai_obj in sorted(manual_map.items()):
            r_cards = [c for c in today_cards if safe_int(c.get("場次")) == rn_k]
            if not r_cards:
                continue
            o_row = latest_odds_by_race.get(rn_k, {})
            tac_fb = extract_tactical_feedback(ai_obj)
            q_res = analyze_race_quant(
                race_no=rn_k,
                r_cards=r_cards,
                horse_map=horse_map,
                runs_by_hid=runs_by_hid,
                trials_by_hid=trials_by_hid,
                std_lookup=std_lookup,
                weather_row=w_latest,
                odds_row=o_row,
                postmortem_rows=post_rows,
                target_date=target_date,
                tactical_overrides=tac_fb,
            )
            if tac_fb and q_res.get("mc_summary", {}).get("tactical_feedback"):
                print(f"  └─ [戰術回饋重算] {q_res['mc_summary']['tactical_feedback']}")
            row_18 = assemble_18col_row(q_res, ai_obj, o_row, now_str, is_flagship_gemini=True)
            imp_rows.append(row_18)
            print(f"[手機旗艦 Gemini 匯入] 第 {rn_k} 場：{row_18[5]} | {row_18[10]}")

        if imp_rows and not args.dry_run and ws_ai:
            upsert_composite_sheet(ws_ai, AI_HEADERS, (1, 2), imp_rows)
            print(f"已將 {len(imp_rows)} 場手機 Gemini 旗艦推演永久寫入《{AI_SHEET_TITLE}》！")
        return

    existing_ai_by_race: dict[int, dict] = {}
    for a in ai_rows:
        if norm_date(a.get("賽日")) == target_date:
            rn = safe_int(a.get("場次"))
            if rn:
                existing_ai_by_race[rn] = a

    locked_gemini_rnos: list[int] = []
    pending_tasks: list[tuple[int, list[dict], dict, dict]] = []
    for rno in target_race_nos:
        if rno in completed_rnos and not args.include_finished:
            print(f"第 {rno} 場已有官方賽果，依鎖定原則跳過不覆寫。")
            continue

        o_row = latest_odds_by_race.get(rno, {})
        prev_ai = existing_ai_by_race.get(rno)
        if prev_ai and is_flagship_gemini_row(prev_ai) and not args.overwrite_gemini:
            prev_ts = str(prev_ai.get("更新時間(HKT)", ""))
            print(
                f"第 {rno} 場已由旗艦 Gemini 鎖定分析 ({prev_ts})，"
                "無視更新時間、落飛及跑線觸發，禁止 OpenRouter 自動覆寫。"
            )
            locked_gemini_rnos.append(rno)
            continue

        if prev_ai and not args.force and not new_bias_triggered:
            prev_ts = str(prev_ai.get("更新時間(HKT)", ""))
            latest_data_ts = max(
                str(o_row.get("擷取時間(HKT)", "")),
                str(w_latest.get("擷取時間(HKT)", "")),
            )
            steam_txt = str(o_row.get("熱門變動與落飛提示", ""))
            was_blind = "待開盤" in str(prev_ai.get("動態PQ開關", "")) or "盲測" in str(prev_ai.get("判定標籤", ""))
            has_fresh_steam = ("落飛" in steam_txt or "急落" in steam_txt) and (latest_data_ts > prev_ts)

            # 節省免費每日 50 次額度：已有正式開盤分析且無新落飛/跑道偏移時，不重複呼叫 LLM
            if not was_blind and not has_fresh_steam:
                print(f"第 {rno} 場已有穩定分析 ({prev_ts}) 且無新落飛/跑線突變，節省免費額度略過重算。")
                continue

        r_cards = [c for c in today_cards if safe_int(c.get("場次")) == rno]
        q_res = analyze_race_quant(
            race_no=rno,
            r_cards=r_cards,
            horse_map=horse_map,
            runs_by_hid=runs_by_hid,
            trials_by_hid=trials_by_hid,
            std_lookup=std_lookup,
            weather_row=w_latest,
            odds_row=o_row,
            postmortem_rows=post_rows,
            target_date=target_date,
        )
        pending_tasks.append((rno, r_cards, q_res, o_row))

    batch_schema_prompt = (
        "你是《賽事深度分析師 v6.4 全雲端版》。請嚴格遵守系統規則（先按純實力與支持因素選出最有機會入前二的 3 匹馬，完全尊重並容許 A1/A2/A3 實力馬入圍，同時絕不因任何馬匹賠率高／冷門而排除，凡具往績、2D MC、試閘、配備、降班、步速、落飛或位置剪刀差等支持因素之冷門於所有班次均須納入考慮；全班次含第五班只要 3注Q均價>=8.5倍且單注>=5.0倍即達ACTION標準，冷門賠率不設上限；破除1-4檔機械鎖死、優先看預期實際走位、"
        "納入見習減磅真實+-磅、單邊檔位自檢、魔鬼代言人自檢、時間必須附帶掛牌與*場次），針對輸入的一或多場賽事量化簡報進行深度推理。\n"
        "實戰覆盤五大紀律：① 全班次（含第五班）不設冷門賠率上限，亦不強制五班只能少注；只要實力與支持度達標且避開過熱短飛（3注Q均價>=8.5倍、單注>=5.0倍；MICRO Q>=8.0倍 / PQ>=5.5倍 / WIN>=5.0倍），即可按實力建議 ACTION 3馬複式或 MICRO 1–2注；僅在過熱短飛（核心雙熱Q<5.0倍且第三腳無邊際優勢）、同場>=4匹初出馬黑盒局、或核心塞車率>=50%非單騎領放時轉 PASS；"
        "② 賠率快照距今逾 25 分鐘嚴禁把早盤落飛當臨場真飛；高賠冷門若臨場明顯落飛（現價>18倍仍急跌>=20–25%）亦視為有效支持訊號（絕不因高賠率而無視）；極端位置剪刀差（獨贏>=9倍且位置<=2.2倍，或獨贏>=10倍且位置<=2.8倍且W/P>=5.5，不設獨贏上限）須強制拉入候選審查；"
        "③ 3馬複式先以實力與支持理據選馬（歡迎 A1/A2/A3 實力馬坐鎮，亦歡迎有理據高賠冷門入圍），單騎放頭局禁止全選純後追（即使領放馬屬高賠冷門亦須審視）；嚴格區分沙田與谷草往績（沙田優先看沙田同場實績與降班馬）；傷癒久休>60日且有獸醫不良於行紀錄兼無親試者禁止作核心膽；"
        "④ 沙田全天候泥地為獨立場地絕不套用草地跑線偏移；少於 10 匹馬之少馬場次不計入跑道偏移樣本；即使草地場中 🔴 偏移亦設上限，嚴禁踢走 2D MC 前三且臨場落飛的外檔強馬。\n"
        "請只輸出純 JSON 物件（不要加 Markdown 註解），頂層以場次編號字串為 key，格式如下：\n"
        "{\n"
        '  "races": {\n'
        '    "1": {\n'
        '      "status": "ACTION 或 MICRO 或 PASS",\n'
        '      "status_label": "🟢 步速錯配價值出擊 / 🟡 輕注冷PQ狙擊 / 🔴 均勢混戰觀望",\n'
        '      "geometry_tag": "完整場地與移欄幾何標籤",\n'
        '      "pace_tag": "步速預判標籤",\n'
        '      "pace_override": "FAST / NORMAL / SLOW (選填，供2D物理引擎重算)",\n'
        '      "tactical_overrides": [{"no": 6, "early_shift": -1.5, "pref_lane": 1, "finish_adj": -0.05, "note": "搶放貼欄"}],\n'
        '      "script_tag": "觸發劇本",\n'
        '      "core_horse_numbers": [核心推介馬號整數陣列，2至3匹],\n'
        '      "bet_mode": "建議投注陣式",\n'
        '      "bet_combo": "建議投注組合（含馬號與馬名）",\n'
        '      "pool_math": "彩池數學與實賠檢核說明",\n'
        '      "pq_switch": "開啟（說明加補組合） 或 關閉",\n'
        '      "core_reasons": ["理據1...", "理據2...", "【單邊檔位自檢】..."],\n'
        '      "da_fav_solid": "① 熱門/被排除強馬穩陣點：...",\n'
        '      "da_upset_risk": "② 最大翻車劇本：...",\n'
        '      "focus_horses": [{"horse_no": 6, "tag": "定位<=10字", "note": "短評<=35字"}]\n'
        "    }\n"
        "  }\n"
        "}"
    )
    full_sys_prompt = f"{skill_text}\n\n{batch_schema_prompt}"

    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M")
    generated_rows: list[list[str]] = []
    summary_md = [
        f"## 🏇 HKJC 雲端 AI 賽事分析報告（{target_date}｜{now_str} HKT）",
        f"- **運算引擎**：`hkjc_quant.py` v6.4 物理引擎 + **{provider_cfg['label']}**",
    ]
    if pm_quant:
        summary_md.append(f"- **場中滾動覆盤（{pm_quant['scope_label']}）**：{pm_quant['override_txt']}")
    summary_md.extend(["", "| 場次 | 途程/班次 | 出擊判定 | 核心推介組合 | 實賠檢核 |", "| :--- | :--- | :--- | :--- | :--- |"])

    # 按 BATCH_SIZE (預設每次 2 場) 打包呼叫，並設有總耗時保護閘門（超過 6 分鐘自動切換物理引擎秒出結果，絕不卡死 Action）
    step_n = max(1, BATCH_SIZE)
    llm_t0 = time.time()
    for start_i in range(0, len(pending_tasks), step_n):
        chunk = pending_tasks[start_i : start_i + step_n]
        ai_by_rno: dict[str, dict] = {}

        if has_llm and (time.time() - llm_t0) < MAX_TOTAL_LLM_SECONDS:
            batch_payload = [build_race_dossier_dict(q_res, w_latest, o_row) for _, _, q_res, o_row in chunk]
            r_labels = ", ".join(f"R{rno}" for rno, _, _, _ in chunk)
            print(f"[AI 打包推理] 正在分析 {r_labels}（單次請求涵蓋 {len(chunk)} 場）...")
            batch_resp = call_llm_json(
                full_sys_prompt,
                f"請精簡扼要分析以下 {target_date} 共 {len(chunk)} 場數據，按 races.<場次編號> 回傳純 JSON：\n"
                + json.dumps(batch_payload, ensure_ascii=False),
                provider_cfg,
            )
            if isinstance(batch_resp, dict):
                races_obj = batch_resp.get("races") if isinstance(batch_resp.get("races"), dict) else batch_resp
                for k, v in races_obj.items():
                    k_clean = re.sub(r"[^\d]", "", str(k))
                    if k_clean and isinstance(v, dict):
                        ai_by_rno[k_clean] = v
            time.sleep(2.0)

        for rno, r_cards, q_res, o_row in chunk:
            ai_json = ai_by_rno.get(str(rno))
            tac_fb = extract_tactical_feedback(ai_json)
            if tac_fb:
                q_res = analyze_race_quant(
                    race_no=rno,
                    r_cards=r_cards,
                    horse_map=horse_map,
                    runs_by_hid=runs_by_hid,
                    trials_by_hid=trials_by_hid,
                    std_lookup=std_lookup,
                    weather_row=w_latest,
                    odds_row=o_row,
                    postmortem_rows=post_rows,
                    target_date=target_date,
                    tactical_overrides=tac_fb,
                )
                print(f"  └─ [R{rno} 戰術回饋重算] {q_res.get('mc_summary', {}).get('tactical_feedback', '')}")
            row_18 = assemble_18col_row(q_res, ai_json, o_row, now_str)
            generated_rows.append(row_18)
            print(f"第 {rno} 場分析完成：{row_18[4]} | {row_18[5]} | {row_18[10]}")
            summary_md.append(
                f"| R{rno} | {q_res['distance']}m {q_res['race_class']} | **{row_18[5]}** | {row_18[10]} | {row_18[11]} |"
            )

    if generated_rows:
        if args.dry_run:
            print(f"[DRY-RUN] 共完成 {len(generated_rows)} 場分析預覽，未寫入 Google Sheets。")
        elif ws_ai:
            upsert_composite_sheet(ws_ai, AI_HEADERS, (1, 2), generated_rows)
            print(f"已成功將 {len(generated_rows)} 場 v6.4 分析寫回《{AI_SHEET_TITLE}》！")
    else:
        summary_md.append("| - | - | 無需重算 | 所有未完賽場次均已有最新穩定分析 | - |")

    if locked_gemini_rnos:
        locked_lbl = ", ".join(f"R{r}" for r in locked_gemini_rnos)
        summary_md.append(f"\n> 🔒 **旗艦 Gemini 保護鎖定（不覆寫）**：`{locked_lbl}` 已由 Antigravity／旗艦 Gemini 分析，OpenRouter 自動排程與一般重算已略過。")

    write_step_summary(summary_md)


if __name__ == "__main__":
    main()

from datetime import datetime, timedelta, timezone
import sys
import types
import unittest

try:
    from cloud_ai_analyst import resolve_schedule_decision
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
    from cloud_ai_analyst import resolve_schedule_decision

HKT = timezone(timedelta(hours=8))


def _dt(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=HKT)


class TestScheduleGatekeeper(unittest.TestCase):
    def test_non_raceday_schedule(self):
        cards = ["2026/12/26"]  # today is 12/24 (non-race day)
        self.assertEqual(resolve_schedule_decision("prerace_am", _dt(2026, 12, 24, 8, 30), cards, [], [])[0], "prerace")
        self.assertEqual(resolve_schedule_decision("prerace_pm", _dt(2026, 12, 24, 18, 30), cards, [], [])[0], "prerace")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 24, 12, 20), cards, [], [])[0], "skip")
        self.assertEqual(resolve_schedule_decision("postrace_day", _dt(2026, 12, 24, 19, 45), cards, [], [])[0], "skip")
        self.assertEqual(resolve_schedule_decision("postrace_night", _dt(2026, 12, 24, 0, 20), cards, [], [])[0], "skip")

    def test_holiday_day_meeting(self):
        # 2026/12/25 Fri holiday day race starting 12:30 HKT
        cards = ["2026/12/25"]
        weather = [{"賽日": "2026/12/25", "擷取時間(HKT)": "2026-12-25 08:30", "距首場開賽(分鐘)": "240"}]
        stale_ai = [{"賽日": "2026/12/25", "更新時間(HKT)": "2026-12-25 08:35"}]
        fresh_ai = [{"賽日": "2026/12/25", "更新時間(HKT)": "2026-12-25 10:55"}]

        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 25, 9, 30), cards, weather, stale_ai)[0], "skip")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 25, 10, 50), cards, weather, stale_ai)[0], "weather")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 25, 11, 20), cards, weather, fresh_ai)[0], "weather_light")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 25, 14, 20), cards, weather, fresh_ai)[0], "weather")
        self.assertEqual(resolve_schedule_decision("postrace_day", _dt(2026, 12, 25, 19, 45), cards, weather, fresh_ai)[0], "postrace")
        self.assertEqual(resolve_schedule_decision("postrace_night", _dt(2026, 12, 26, 0, 20), cards, weather, fresh_ai)[0], "skip")

    def test_night_meeting(self):
        # 2026/12/23 Wed night race starting 18:45 HKT
        cards = ["2026/12/23"]
        weather = [{"賽日": "2026/12/23", "擷取時間(HKT)": "2026-12-23 08:30", "距首場開賽(分鐘)": "615"}]
        stale_ai = [{"賽日": "2026/12/23", "更新時間(HKT)": "2026-12-23 08:35"}]
        fresh_ai = [{"賽日": "2026/12/23", "更新時間(HKT)": "2026-12-23 16:55"}]

        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 23, 12, 20), cards, weather, stale_ai)[0], "skip")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 23, 16, 50), cards, weather, stale_ai)[0], "weather")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 23, 17, 20), cards, weather, fresh_ai)[0], "weather_light")
        self.assertEqual(resolve_schedule_decision("prerace_pm", _dt(2026, 12, 23, 18, 30), cards, weather, fresh_ai)[0], "weather_light")
        self.assertEqual(resolve_schedule_decision("postrace_day", _dt(2026, 12, 23, 19, 45), cards, weather, fresh_ai)[0], "skip")
        self.assertEqual(resolve_schedule_decision("poll", _dt(2026, 12, 23, 20, 20), cards, weather, fresh_ai)[0], "weather")
        self.assertEqual(resolve_schedule_decision("postrace_night", _dt(2026, 12, 24, 0, 20), cards, weather, fresh_ai)[0], "postrace")


if __name__ == "__main__":
    unittest.main()

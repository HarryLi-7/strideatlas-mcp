import asyncio
import json
import unittest
from unittest.mock import Mock

from garmin_mcp_cn import server, snapshot

DAY = "2025-06-01"


def sample():
    sdk = Mock()
    sdk.get_sleep_data.return_value = {"dailySleepDTO": {
        "calendarDate": DAY, "sleepTimeSeconds": 27000, "deepSleepSeconds": 3600}}
    sdk.get_hrv_data.return_value = {"hrvSummary": {"calendarDate": DAY, "lastNightAvg": 58}}
    sdk.get_stats.return_value = {"calendarDate": DAY, "restingHeartRate": 51,
                                  "bodyBatteryAtWakeTime": 86, "averageStressLevel": 0}
    sdk.get_body_battery.return_value = [{"date": DAY, "bodyBatteryMostRecentValue": 41}]
    sdk.get_device_last_used.return_value = {"lastUsedDeviceName": "PRIVATE",
                                            "lastUsedDeviceUploadTime": 1_748_764_800_000}
    sdk.get_activities.return_value = []
    return sdk


class Views(unittest.TestCase):
    def test_wellness_mcp(self):
        sdk = sample()
        app = server.build(sdk)
        response = asyncio.run(app.call_tool("get_daily_training_snapshot",
                                             {"date": DAY, "view": "wellness"}))
        result = json.loads(response[0].text)
        self.assertEqual(result["request_count"], 5)
        self.assertEqual(len(sdk.method_calls), 5)
        sdk.get_body_battery.assert_called_once_with(DAY, DAY)
        sdk.get_activities.assert_not_called()
        self.assertEqual(result["body_battery"]["current"], 41)
        self.assertEqual(result["body_battery"]["at_wake"], 86)
        self.assertEqual(result["sleep"]["stages"]["total_sleep_seconds"], 27000)
        self.assertEqual(result["hrv"]["last_night_avg_ms"], 58)
        self.assertEqual(result["rhr"]["resting_heart_rate_bpm"], 51)
        self.assertEqual(result["stress"]["average_stress_level"], 0)
        self.assertNotIn("PRIVATE", response[0].text)

    def test_summary_coverage(self):
        full = snapshot.build_daily_training_snapshot(sample(), DAY)
        brief = snapshot.build_daily_training_snapshot(sample(), DAY, view="summary")
        self.assertIn("requests", full)
        self.assertNotIn("requests", brief)
        self.assertEqual(full["request_count"], brief["request_count"])
        self.assertEqual(full["running_km"], brief["running_km"])
        self.assertNotIn("items", brief["activities_72h"])
        self.assertNotIn("PRIVATE", json.dumps(brief))
        for name, trend in brief["trends"].items():
            self.assertNotIn("rows", trend)
            key = "weeks_with_data" if name == "stress_4w" else "days_with_data"
            self.assertEqual(trend[key], full["trends"][name][key])

    def test_mismatched_date(self):
        for view in ("full", "summary", "wellness"):
            sdk = sample()
            sdk.get_stats.return_value["calendarDate"] = "2025-05-31"
            result = snapshot.build_daily_training_snapshot(sdk, DAY, view=view)
            self.assertEqual(result["error_type"], "date_mismatch")
            self.assertNotIn("rhr", result)

    def test_missing(self):
        sdk = sample()
        sdk.get_hrv_data.return_value = {}
        sdk.get_body_battery.return_value[0]["date"] = "2025-05-31"
        result = snapshot.build_daily_training_snapshot(sdk, DAY, view="wellness")
        self.assertEqual(result["status"], "partial")
        self.assertIsNone(result["hrv"]["last_night_avg_ms"])
        self.assertIsNone(result["body_battery"]["current"])

    def test_fatal_stops_calls(self):
        for error, kind in [(TimeoutError("PRIVATE"), "timeout"),
                            (ValueError("API Error 429 PRIVATE"), "rate_limited"),
                            (ValueError("API Error 401 PRIVATE"), "auth_expired_or_rejected")]:
            sdk = sample()
            sdk.get_sleep_data.side_effect = error
            result = snapshot.build_daily_training_snapshot(sdk, DAY, view="wellness")
            self.assertEqual(result["error_type"], kind)
            self.assertEqual(len(sdk.method_calls), 1)
            self.assertNotIn("PRIVATE", json.dumps(result))

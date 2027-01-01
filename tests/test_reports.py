import asyncio
import json
import unittest
from datetime import date, datetime
from unittest.mock import Mock

from garmin_mcp_cn import server, snapshot


class Reports(unittest.TestCase):
    def setUp(self):
        self.api = Mock(profile_id=1)
        self.app = server.build(self.api)
        self.dates = dict(start_date="2025-05-01", end_date="2025-05-03")

    def call(self, tool, **params):
        return json.loads(asyncio.run(self.app.call_tool(tool, params))[0].text)

    def test_totals_local_dates(self):
        row = dict(activityId=1, activityType="trail_running", distance=1004.6,
                   startTimeGMT="2025-04-30T13:00:00Z", startTimeLocal="2025-05-01 01:00:00")
        self.api.get_activities_by_date.return_value = [
            row, row, dict(row, activityId=2, activityType="treadmill_running"),
            dict(row, activityId=3, activityType="walking")]
        r = self.call("get_running_totals", **self.dates)
        self.assertEqual((r["runs"], r["distance_km"]), (2, 2.01))
        self.api.get_activities_by_date.assert_called_once_with("2025-05-01", "2025-05-03")

    def test_missing_distance(self):
        self.api.get_activities_by_date.return_value = [
            dict(activityType="running", startTimeLocal="2025-05-02 10:00:00")]
        r = self.call("get_running_totals", **self.dates)
        self.assertEqual(r["status"], "partial")
        self.assertIsNone(r["distance_km"])

    def test_range_guard(self):
        for tool in ("get_running_totals", "get_wellness_trend"):
            for end in ("2025-04-30", "2025-06-01"):
                r = self.call(tool, start_date="2025-05-01", end_date=end)
                self.assertEqual(r["status"], "error")
        self.assertFalse(self.api.mock_calls)

    def test_separate_coverage(self):
        self.api.get_sleep_daily.return_value = [
            {"calendarDate": "2025-05-01", "values": {"sleepTimeSeconds": 600}}]
        self.api.get_hrv_data_range.return_value = [
            {"calendarDate": "2025-05-02", "lastNightAvg": 50},
            {"calendarDate": "2025-05-03", "lastNightAvg": 60}]
        r = self.call("get_wellness_trend", **self.dates)
        self.assertEqual(r["status"], "partial")
        self.assertEqual(r["summary"]["sleep_seconds"]["valid_days"], 1)
        self.assertEqual(r["summary"]["night_hrv_ms"]["mean"], 55)
        self.assertIsNone(r["daily"][0]["night_hrv_ms"])
        self.assertEqual(len(self.api.method_calls), 2)

    def test_trend_timeout(self):
        self.api.get_sleep_daily.side_effect = TimeoutError("PRIVATE")
        r = self.call("get_wellness_trend", **self.dates)
        self.assertEqual(r["status"], "error")
        self.assertNotIn("PRIVATE", str(r))
        self.api.get_hrv_data_range.assert_not_called()

    def test_shoes(self):
        shoe = dict(gearTypeName="Shoes", gearStatusName="active", displayName="A",
                    uuid="PRIVATE", maximumMeters=500000)
        self.api.get_gear.return_value = [
            shoe, shoe, dict(shoe, gearStatusName="retired", uuid="other"),
            dict(shoe, gearTypeName="Bike", uuid="bike")]
        self.api.get_gear_stats.return_value = {"totalDistance": 1234}
        r = self.call("get_shoe_mileage")
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["shoes"][0]["distance_km"], 1.234)
        self.assertNotIn("PRIVATE", str(r))
        self.api.get_gear_stats.assert_called_once_with("PRIVATE")
        self.assertEqual(self.call("get_shoe_mileage", include_retired=True)["count"], 2)

    def test_stats_cap_and_abort(self):
        self.api.get_gear.return_value = [
            dict(gearTypeName="Shoes", gearStatusName="active", uuid=str(i)) for i in range(21)]
        self.api.get_gear_stats.return_value = {"totalDistance": 0}
        r = self.call("get_shoe_mileage")
        self.assertEqual(r["status"], "partial")
        self.assertEqual(self.api.get_gear_stats.call_count, 20)
        self.assertIsNone(r["shoes"][-1]["distance_km"])
        self.api.get_gear_stats.side_effect = TimeoutError("PRIVATE")
        r = self.call("get_shoe_mileage")
        self.assertEqual(r["request_count"], 2)
        self.assertNotIn("PRIVATE", str(r))

    def test_coach(self):
        self.api.get_scheduled_workouts.return_value = {"calendarItems": [
            {"date": "2025-05-01", "title": "A"}, {"date": "2025-05-02", "title": "B"}]}
        self.api.query_garmin_graphql.return_value = {"data": {"trainingPlanScalar": {
            "trainingPlanWorkoutScheduleDTOS": [{"planName": "P", "workoutScheduleSummaries": [
                {"scheduleDate": "2025-05-01", "estimatedDurationInSecs": 900},
                {"scheduleDate": "2025-05-02"}]}]}}}
        r = self.call("get_training_day", calendar_date="2025-05-01")
        self.assertEqual(len(r["calendar"]), 1)
        self.assertEqual([v["duration_seconds"] for v in r["coach"]], [900])
        self.api.query_garmin_graphql.side_effect = ConnectionError("PRIVATE")
        r = self.call("get_training_day", calendar_date="2025-05-01")
        self.assertEqual(r["status"], "partial")
        self.assertIsNone(r["coach"])
        self.assertNotIn("PRIVATE", str(r))

    def test_sample_time(self):
        day = date(2025, 5, 1)
        ms = int(datetime(2025, 5, 1, 15, 10, tzinfo=snapshot.TZ).timestamp() * 1000)
        self.api.get_body_battery.return_value = [{
            "date": day.isoformat(), "endTimestampGMT": "2025-05-01T07:30:00.0",
            "bodyBatteryValuesArray": [[ms, 65], [ms - 60000, 66]]}]
        def battery():
            return self.call("get_daily_training_snapshot", date=day.isoformat(),
                             view="wellness")["body_battery"]
        b = battery()
        self.assertEqual(b["last_sample_local"], "2025-05-01T15:10:00+08:00")
        self.assertEqual(b["interval_end_local"], "2025-05-01T15:30:00+08:00")
        self.api.get_body_battery.return_value[0]["bodyBatteryMostRecentValue"] = 55
        self.assertIsNone(battery()["last_sample_local"])

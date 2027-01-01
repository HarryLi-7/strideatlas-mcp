"""Only explicitly listed SDK methods are exposed. No generic API proxy."""
import json
import inspect
from datetime import date as Date
from functools import wraps
from threading import Lock

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import PositiveInt

from . import snapshot, reports


USAGE = {
    "get_devices": "List paired devices and IDs. For last upload use get_device_last_used.",
    "get_device_last_used": "Last-used device and upload time; individual metrics may still be missing.",
    "get_personal_record": "Read Garmin personal records across sports, not a date-filtered activity list.",
    "get_activities": "Recent completed activities and activityId. Start at offset 0; use limit=1 for latest.",
    "get_activities_by_date": "Completed activity details by date. For running totals use get_running_totals.",
    "get_activity": "One completed activity by activityId from get_activities, not a workout template.",
    "get_activity_splits": "Laps of a completed activity by activityId; use for per-lap review.",
    "get_activity_gear": "Equipment assigned to one completed activity by activityId.",
    "get_workouts": "Saved workout templates and workoutId, not completed activities or calendar entries.",
    "get_sleep_summary": "Single-night sleep details without time series. For multiple metrics use get_daily_training_snapshot view=wellness.",
    "get_sleep_data": "Detailed sleep including time series; prefer get_sleep_summary for totals.",
    "get_hrv_trend": "Daily HRV summaries across dates, without intranight samples.",
    "get_body_battery": "Body Battery records over a range. For wake and latest values use get_daily_training_snapshot view=wellness.",
}


def build(api, archive=False, write=False, *, read_session=None):
    if read_session and (archive or write or api is not None):
        raise ValueError("Per-call sessions require read-only mode")
    app = FastMCP("StrideAtlas MCP")
    gate = Lock()
    if write:
        from .approval import Approval
        approval = Approval()

    class Tools:
        """Serialize calls for one SDK session and redact unexpected exceptions."""
        def __init__(self, readonly):
            self.readonly = readonly

        def tool(self, **options):
            def register(fn):
                @wraps(fn)
                def call(*args, **kwargs):
                    nonlocal api
                    try:
                        with gate:
                            if not self.readonly and fn.__name__ in {
                                "manage_running_shoes", "manage_custom_workout",
                                "schedule_custom_workout", "edit_activity_metadata",
                            }:
                                bound = inspect.signature(fn).bind(*args, **kwargs)
                                bound.apply_defaults()
                                blocked = approval.check(fn.__name__, bound.arguments)
                                if blocked:
                                    return json.dumps(blocked)
                            if read_session:
                                with read_session() as current:
                                    api = current
                                    try:
                                        result = fn(*args, **kwargs)
                                    finally:
                                        api = None
                            else:
                                result = fn(*args, **kwargs)
                            if isinstance(result, str):
                                return result
                            return json.dumps(result, ensure_ascii=False, allow_nan=False,
                                              separators=(",", ":"))
                    except Exception as exc:
                        return json.dumps({"status": "error", "type": type(exc).__name__})
                options.setdefault("structured_output", False)
                if self.readonly:
                    options["annotations"] = ToolAnnotations(readOnlyHint=True)
                app.tool(**options)(call)
                return call
            return register

    reads, changes = Tools(True), Tools(False)

    def expose(name, fn, description):
        fn.__name__, fn.__doc__ = name, USAGE.get(name, name.replace("_", " ")) + description
        reads.tool()(fn)

    def simple(name):
        def query():
            return getattr(api, name)()
        expose(name, query, "")

    for name in ("get_devices", "get_device_last_used", "get_personal_record",
                 "get_lactate_threshold", "get_race_predictions", "get_heart_rate_zones"):
        simple(name)

    @reads.tool()
    def get_gear():
        """Raw gear inventory. maximumMeters is a limit. Use get_shoe_mileage for actual totals."""
        return api.get_gear(str(api.profile_id))

    def activity(name):
        def query(activity_id: PositiveInt):
            return getattr(api, name)(str(activity_id))
        expose(name, query, " Requires a positive activityId.")

    for suffix in ("", "_splits", "_typed_splits", "_split_summaries", "_gear",
                   "_exercise_sets", "_weather", "_hr_in_timezones"):
        activity("get_activity" + suffix)

    def daily(name, method, keys=None):
        def query(date: Date):
            data = getattr(api, method)(date.isoformat())
            if keys and isinstance(data, dict):
                return {k: data[k] for k in keys if k in data}
            return data
        expose(name, query, " (YYYY-MM-DD)")

    for name in ("get_sleep_data", "get_spo2_data", "get_hrv_data", "get_rhr_day",
                 "get_stats", "get_training_status"):
        daily(name, name)
    daily("get_sleep_summary", "get_sleep_data", ("dailySleepDTO", "avgOvernightHrv", "restingHeartRate"))
    daily("get_training_load_balance", "get_training_four_week_load_balance")
    daily("get_stress_summary", "get_stress_data", ("avgStressLevel", "maxStressLevel", "stressDuration"))
    daily("get_respiration_summary", "get_respiration_data",
          ("avgWakingRespirationValue", "avgSleepRespirationValue", "lowestRespirationValue", "highestRespirationValue"))

    def period(name, method):
        def query(start_date: Date, end_date: Date):
            if not 0 <= (end_date - start_date).days <= 30:
                raise ValueError("Specify 1–31 days")
            return getattr(api, method)(start_date.isoformat(), end_date.isoformat())
        expose(name, query, " (YYYY-MM-DD inclusive, max 31 days)")

    period("get_activities_by_date", "get_activities_by_date")
    period("get_hrv_trend", "get_hrv_data_range")
    period("get_vo2max_trend", "get_max_metrics_range")
    period("get_body_battery", "get_body_battery")

    def page(name):
        def query(start: int = 0, limit: int = 20):
            if start < 0 or not 1 <= limit <= 100:
                raise ValueError("Invalid page")
            return getattr(api, name)(start, limit)
        expose(name, query, " (limit 1–100)")

    page("get_activities")
    page("get_workouts")

    @reads.tool()
    def get_workout_by_id(workout_id: PositiveInt):
        """Read one workout."""
        return api.get_workout_by_id(workout_id)

    @reads.tool()
    def get_scheduled_workouts(year: int, month: int):
        """Monthly calendar (month 1–12). For one day including Coach use get_training_day."""
        return api.get_scheduled_workouts(year, month)

    @reads.tool()
    def get_calendar_events(year: int, month: int):
        """Monthly events, excluding ordinary training sessions."""
        rows = api.get_scheduled_workouts(year, month)["calendarItems"]
        return [row for row in rows if row.get("itemType") == "event"]

    @reads.tool()
    def get_garmin_coach_workouts(calendar_date: Date):
        """Return Coach plan schedules for a calendar date."""
        return reports.coach(api, calendar_date)
    snapshot.register(reads, lambda: api)
    reports.register(reads, lambda: api)
    if archive:
        from . import incremental, extensions
        extensions.register_archives(changes, api)
        incremental.register(changes, lambda: api)
    if write:
        from . import calendar_activity, extensions, shoes
        extensions.register_workouts(changes, api)
        shoes.register(changes, lambda: api)
        calendar_activity.register(changes, lambda: api)
    return app

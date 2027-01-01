"""Read-only daily training snapshot built on the installed garminconnect client.

The module is deliberately offline-testable: it never creates a Garmin client,
never reads credentials, never writes files and never performs network I/O by
itself. The caller injects a zero-argument client factory when registering the
MCP tool with :func:`register`.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Literal

TZ = timezone(timedelta(hours=8))
TIMEZONE = "UTC+08:00"
TOOL_NAME = "get_daily_training_snapshot"
SCHEMA_VERSION = 1

TREND_DAYS = 7
STRESS_TREND_WEEKS = 4
ACTIVITY_PAGE_SIZE = 100
MAX_ACTIVITY_PAGES = 3
FIXED_ENDPOINT_COUNT = 10
OPTIONAL_DEVICE_LOOKUP_COUNT = 1
RUNNING_PARENT_TYPE_ID = 17
RUNNING_TYPE_KEYS = frozenset({
    "run", "running", "trail_running", "treadmill_running", "track_running",
    "indoor_running", "street_running", "virtual_run", "trail_run",
    "treadmill_run", "indoor_run", "track_run", "ultra_run",
})

NOTES = [
    "Descriptive Garmin Connect API snapshot only; not a diagnosis, medical advice, or an automatic training decision.",
    "Timestamps are converted to UTC+08:00; sleep start/end are converted from Garmin GMT epoch fields, not China local timestamp fields.",
    "Missing values stay null and missing dates are not zero-filled; an empty activity list is a valid zero-activity result.",
    "last_sync is Garmin's last-used device upload time (lastUsedDeviceUploadTime), not the local snapshot run time and not proof that every data section has synced.",
    "72h activity is the trailing 72 hours ending at captured_at_local for the current day (or at D+1 00:00 for a past day); 7d/28d running km use UTC+08:00 calendar days D-6..D and D-27..D, left-closed/right-open.",
    "Running km sums Garmin activity distance for running-type activities; incomplete pagination or missing distance is marked partial rather than treated as a full total.",
]


# ---------------------------------------------------------------------------
# Generic value and time helpers
# ---------------------------------------------------------------------------

def _num(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _identifier(value: Any) -> int | str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _first_num(mapping: Any, *keys: str) -> int | float | None:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        number = _num(mapping.get(key))
        if number is not None:
            return number
    return None


def _first_text(mapping: Any, *keys: str) -> str | None:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        text = _text(mapping.get(key))
        if text is not None:
            return text
    return None


def _extra(state: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in state.items() if key != "status"}


def _ms_to_datetime(value: Any) -> datetime | None:
    ms = _num(value)
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=TZ)
    except (OverflowError, OSError, ValueError):
        return None


def _ms_to_local_iso(value: Any) -> str | None:
    dt = _ms_to_datetime(value)
    return dt.isoformat(timespec="seconds") if dt is not None else None


def _optional_day(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.isoformat() == value else None


def _parse_day_strict(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("date_must_be_YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("date_must_be_YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise ValueError("date_must_be_YYYY-MM-DD")
    return parsed


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=TZ)


def _iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def _parse_clock(value: Any, *, assume_tz: timezone) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=assume_tz)
    return parsed.astimezone(TZ)


def _json_arg(value: Any) -> Any:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return value
    return str(value)


# ---------------------------------------------------------------------------
# Error classification and request runner
# ---------------------------------------------------------------------------

def _classify_error(error: BaseException) -> tuple[str, bool]:
    """Map an exception to a sanitized error type and whether to abort requests."""
    current: BaseException | None = error
    for _ in range(8):
        if current is None:
            break
        name = type(current).__name__.lower()
        message = str(current)
        if "authentication" in name or "unauthorized" in name or re.search(
            r"\b(?:API )?Error (?:401|403)\b", message
        ):
            return "auth_expired_or_rejected", True
        if "toomanyrequests" in name or "ratelimit" in name or re.search(
            r"\b(?:API )?Error 429\b", message
        ):
            return "rate_limited", True
        if "timeout" in name or re.search(r"\btimed out\b", message, re.I):
            return "timeout", True
        if "connection" in name or "connectionerror" in name:
            return "connection_error", True
        if "notfound" in name or re.search(r"\b(?:API )?Error 404\b", message):
            return "not_found_404", False
        current = current.__cause__ or current.__context__
    return "api_call_failed", False


class _Runner:
    """Record requests, isolate section failures and stop after fatal errors."""

    def __init__(self, client: Any):
        self.client = client
        self.requests: list[dict[str, Any]] = []
        self.abort_reason: str | None = None

    def call(self, method_name: str, *args: Any) -> tuple[Any, dict[str, Any] | None]:
        if self.abort_reason is not None:
            return None, {
                "status": "not_attempted",
                "reason": f"aborted_after_{self.abort_reason}",
            }
        method = getattr(self.client, method_name, None)
        if not callable(method):
            return None, {"status": "error", "error_type": "method_unavailable"}
        self.requests.append({
            "method": method_name,
            "args": [_json_arg(arg) for arg in args],
        })
        try:
            return method(*args), None
        except Exception as exc:  # sanitized into states; raw messages never leave
            error_type, fatal = _classify_error(exc)
            if fatal:
                self.abort_reason = error_type
            return None, {"status": "error", "error_type": error_type}


# ---------------------------------------------------------------------------
# Sleep
# ---------------------------------------------------------------------------

def _sleep_skeleton(status: str, day: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "date": day,
        "calendar_date": None,
        "stages": {
            "total_sleep_seconds": None,
            "nap_seconds": None,
            "deep_seconds": None,
            "light_seconds": None,
            "rem_seconds": None,
            "awake_seconds": None,
            "deep_percent": None,
            "light_percent": None,
            "rem_percent": None,
            "sleep_hours": None,
        },
        "scores": {
            "overall": None,
            "qualifier": None,
            "optimal_start": None,
            "optimal_end": None,
            "components": {},
        },
        "sleep_start_local": None,
        "sleep_end_local": None,
        "awake_count": None,
        "restless_moments_count": None,
        "avg_sleep_stress": None,
        "avg_overnight_hrv_ms": None,
        "resting_heart_rate_bpm": None,
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_sleep(runner: _Runner, day: str) -> dict[str, Any]:
    value, err = runner.call("get_sleep_data", day)
    if err is not None:
        return _sleep_skeleton(err["status"], day, _extra(err))
    if not isinstance(value, dict) or not value:
        return _sleep_skeleton("missing", day, {"reason": "no_data_returned"})
    dto = value.get("dailySleepDTO")
    if not isinstance(dto, dict) or not dto:
        return _sleep_skeleton("missing", day, {"reason": "dailySleepDTO_missing"})

    section = _sleep_skeleton("ok", day)
    section["calendar_date"] = _optional_day(dto.get("calendarDate"))
    stages = section["stages"]
    total = _num(dto.get("sleepTimeSeconds"))
    stages["total_sleep_seconds"] = total
    stages["nap_seconds"] = _num(dto.get("napTimeSeconds"))
    for out_key, raw_key in (
        ("deep_seconds", "deepSleepSeconds"),
        ("light_seconds", "lightSleepSeconds"),
        ("rem_seconds", "remSleepSeconds"),
        ("awake_seconds", "awakeSleepSeconds"),
    ):
        stages[out_key] = _num(dto.get(raw_key))
    if total is not None and total > 0:
        for seconds_key, percent_key in (
            ("deep_seconds", "deep_percent"),
            ("light_seconds", "light_percent"),
            ("rem_seconds", "rem_percent"),
        ):
            if stages[seconds_key] is not None:
                stages[percent_key] = round(stages[seconds_key] / total * 100.0, 1)
    if total is not None:
        stages["sleep_hours"] = round(total / 3600.0, 2)

    scores = section["scores"]
    raw_scores = dto.get("sleepScores")
    if isinstance(raw_scores, dict):
        overall = raw_scores.get("overall")
        if isinstance(overall, dict):
            scores["overall"] = _num(overall.get("value"))
            scores["qualifier"] = _text(overall.get("qualifierKey"))
            scores["optimal_start"] = _num(overall.get("optimalStart"))
            scores["optimal_end"] = _num(overall.get("optimalEnd"))
        for key, component in raw_scores.items():
            if key == "overall":
                continue
            if isinstance(component, dict):
                value_num = _num(component.get("value"))
                if value_num is not None:
                    scores["components"][key] = {
                        "value": value_num,
                        "qualifier": _text(component.get("qualifierKey")),
                    }
            elif _num(component) is not None:
                scores["components"][key] = {"value": _num(component), "qualifier": None}

    section["sleep_start_local"] = _ms_to_local_iso(dto.get("sleepStartTimestampGMT"))
    section["sleep_end_local"] = _ms_to_local_iso(dto.get("sleepEndTimestampGMT"))
    section["awake_count"] = _num(dto.get("awakeCount"))
    section["restless_moments_count"] = _first_not_none(
        _num(value.get("restlessMomentsCount")),
        _num(dto.get("restlessMomentsCount")),
    )
    avg_sleep_stress = _num(dto.get("avgSleepStress"))
    if avg_sleep_stress is None and isinstance(dto.get("sleepStress"), dict):
        avg_sleep_stress = _num(dto["sleepStress"].get("avgSleepStress"))
    section["avg_sleep_stress"] = avg_sleep_stress
    section["avg_overnight_hrv_ms"] = _first_not_none(
        _num(value.get("avgOvernightHrv")),
        _num(dto.get("avgSleepHRV")),
    )
    section["resting_heart_rate_bpm"] = _first_not_none(
        _num(dto.get("restingHeartRate")),
        _num(value.get("restingHeartRate")),
    )
    missing = [
        f"stages.{key}"
        for key in ("total_sleep_seconds", "deep_seconds", "light_seconds", "rem_seconds", "awake_seconds")
        if stages[key] is None
    ]
    if scores["overall"] is None:
        missing.append("scores.overall")
    if section["sleep_start_local"] is None:
        missing.append("sleep_start_local")
    if section["sleep_end_local"] is None:
        missing.append("sleep_end_local")
    section["missing_fields"] = missing
    return section


SLEEP_ROW_KEYS = {
    "total_sleep_seconds": (
        "totalSleepTimeInSeconds", "sleepTimeSeconds", "totalSleepSeconds", "totalSleepTimeSeconds",
    ),
    "deep_seconds": ("deepSleepSeconds", "deepTime", "deepSleepTime", "deepTimeInSeconds"),
    "light_seconds": ("lightSleepSeconds", "lightTime", "lightSleepTime", "lightTimeInSeconds"),
    "rem_seconds": ("remSleepSeconds", "remTime", "remSleepTime", "remTimeInSeconds"),
    "awake_seconds": ("awakeSleepSeconds", "awakeTime", "awakeSleepTime", "awakeTimeInSeconds"),
    "sleep_score": (
        "sleepScore", "sleepScoreValue", "overallSleepScore", "overallSleepScoreValue",
    ),
}
SLEEP_ROW_METRICS = tuple(SLEEP_ROW_KEYS)


def _first_num_in_sources(
    sources: list[dict[str, Any]], keys: tuple[str, ...]
) -> int | float | None:
    for source in sources:
        for key in keys:
            number = _num(source.get(key))
            if number is not None:
                return number
    return None


def _sleep_row_score(sources: list[dict[str, Any]]) -> int | float | None:
    score = _first_num_in_sources(sources, SLEEP_ROW_KEYS["sleep_score"])
    if score is not None:
        return score
    for source in sources:
        scores = source.get("sleepScores")
        if isinstance(scores, dict):
            overall = scores.get("overall")
            if isinstance(overall, dict):
                value = _num(overall.get("value"))
                if value is not None:
                    return value
    return None


def _extract_sleep_row(raw: Any) -> dict[str, Any] | None:
    """Parse one get_sleep_daily row (live nested ``values`` or legacy flat fields)."""
    if not isinstance(raw, dict):
        return None
    dto = raw.get("dailySleepDTO") if isinstance(raw.get("dailySleepDTO"), dict) else raw
    values = dto.get("values") if isinstance(dto.get("values"), dict) else {}
    if not values and isinstance(raw.get("values"), dict):
        values = raw["values"]
    sources = [source for source in (dto, values) if isinstance(source, dict)]
    date_str = _optional_day(
        _first_not_none(
            dto.get("calendarDate"), raw.get("calendarDate"), dto.get("date"),
            raw.get("date"), values.get("calendarDate"),
        )
    )
    if date_str is None:
        return None
    row: dict[str, Any] = {"date": date_str}
    for out_key in (
        "total_sleep_seconds", "deep_seconds", "light_seconds", "rem_seconds",
        "awake_seconds",
    ):
        row[out_key] = _first_num_in_sources(sources, SLEEP_ROW_KEYS[out_key])
    row["sleep_score"] = _sleep_row_score(sources)
    return row


def _sleep_row_has_values(row: dict[str, Any]) -> bool:
    # Awake time alone is not a usable sleep measurement (durations/score still null).
    return any(row.get(key) is not None for key in (
        "total_sleep_seconds", "deep_seconds", "light_seconds", "rem_seconds", "sleep_score",
    ))


def _extract_named_rows(payload: Any, list_keys: tuple[str, ...]) -> tuple[list[Any], bool]:
    """Return (items, shape_recognized) for list-or-envelope API responses."""
    if isinstance(payload, list):
        return payload, True
    if isinstance(payload, dict):
        for key in list_keys:
            if isinstance(payload.get(key), list):
                return payload[key], True
        return [], False
    return [], False


def _sleep_trend_skeleton(status: str, start: str, end: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "window_start": start,
        "window_end": end,
        "days_requested": TREND_DAYS,
        "days_with_data": 0,
        "rows_without_values": 0,
        "rows": [],
        "summary": {
            "average_sleep_seconds": None,
            "average_sleep_score": None,
            "latest_date": None,
            "latest_sleep_seconds": None,
            "latest_sleep_score": None,
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_sleep_trend(runner: _Runner, start: str, day: str) -> dict[str, Any]:
    value, err = runner.call("get_sleep_daily", start, day)
    if err is not None:
        return _sleep_trend_skeleton(err["status"], start, day, _extra(err))
    if value is None or value == [] or value == {}:
        return _sleep_trend_skeleton("missing", start, day, {"reason": "no_data_returned"})
    items, recognized = _extract_named_rows(
        value, ("individualStats", "dailySleepStats", "sleepStats", "data", "results", "items")
    )
    if not recognized:
        if isinstance(value, dict) and any(key in value for key in ("calendarDate", "date")):
            items = [value]
        else:
            return _sleep_trend_skeleton("missing", start, day, {"reason": "unrecognized_response_shape"})
    rows_by_date: dict[str, dict[str, Any]] = {}
    for item in items:
        row = _extract_sleep_row(item)
        if row is None:
            continue
        if start <= row["date"] <= day:
            rows_by_date[row["date"]] = row
    if not rows_by_date:
        return _sleep_trend_skeleton("missing", start, day, {"reason": "no_rows_in_window"})
    rows = [rows_by_date[key] for key in sorted(rows_by_date)]
    rows_with_values = [row for row in rows if _sleep_row_has_values(row)]
    if not rows_with_values:
        return _sleep_trend_skeleton("missing", start, day, {
            "reason": "no_measurable_values",
            "rows": rows,
            "rows_without_values": len(rows),
            "missing_fields": [
                key for key in SLEEP_ROW_METRICS
                if all(row.get(key) is None for row in rows)
            ],
        })
    section = _sleep_trend_skeleton("ok", start, day)
    section["rows"] = rows
    section["rows_without_values"] = len(rows) - len(rows_with_values)
    section["days_with_data"] = len(rows_with_values)
    sleep_values = [
        row["total_sleep_seconds"] for row in rows_with_values
        if row["total_sleep_seconds"] is not None
    ]
    score_values = [
        row["sleep_score"] for row in rows_with_values if row["sleep_score"] is not None
    ]
    latest = rows_with_values[-1]
    section["summary"] = {
        "average_sleep_seconds": round(sum(sleep_values) / len(sleep_values), 1) if sleep_values else None,
        "average_sleep_score": round(sum(score_values) / len(score_values), 1) if score_values else None,
        "latest_date": latest["date"],
        "latest_sleep_seconds": latest["total_sleep_seconds"],
        "latest_sleep_score": latest["sleep_score"],
    }
    return section


# ---------------------------------------------------------------------------
# HRV
# ---------------------------------------------------------------------------

def _hrv_skeleton(status: str, day: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "date": day,
        "calendar_date": None,
        "last_night_avg_ms": None,
        "last_night_5min_high_ms": None,
        "weekly_avg_ms": None,
        "hrv_status": None,
        "feedback_phrase": None,
        "baseline": {
            "low_upper_ms": None,
            "balanced_low_ms": None,
            "balanced_upper_ms": None,
            "marker_value": None,
        },
        "delta": {
            "vs_balanced_low_ms": None,
            "vs_balanced_upper_ms": None,
            "vs_weekly_avg_ms": None,
            "from_balanced_range_ms": None,
            "position": "unknown",
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _hrv_delta(last: Any, low: Any, upper: Any, weekly: Any) -> dict[str, Any]:
    last_num, low_num, upper_num, weekly_num = _num(last), _num(low), _num(upper), _num(weekly)
    delta: dict[str, Any] = {
        "vs_balanced_low_ms": None,
        "vs_balanced_upper_ms": None,
        "vs_weekly_avg_ms": None,
        "from_balanced_range_ms": None,
        "position": "unknown",
    }
    if last_num is None:
        return delta
    if low_num is not None:
        delta["vs_balanced_low_ms"] = round(last_num - low_num, 1)
    if upper_num is not None:
        delta["vs_balanced_upper_ms"] = round(last_num - upper_num, 1)
    if weekly_num is not None:
        delta["vs_weekly_avg_ms"] = round(last_num - weekly_num, 1)
    if low_num is None:
        return delta
    if last_num < low_num:
        delta["from_balanced_range_ms"] = round(last_num - low_num, 1)
        delta["position"] = "below_balanced_low"
    elif upper_num is None:
        return delta
    elif last_num > upper_num:
        delta["from_balanced_range_ms"] = round(last_num - upper_num, 1)
        delta["position"] = "above_balanced_upper"
    else:
        delta["from_balanced_range_ms"] = 0.0
        delta["position"] = "within_balanced_range"
    return delta


def _build_hrv(runner: _Runner, day: str) -> dict[str, Any]:
    value, err = runner.call("get_hrv_data", day)
    if err is not None:
        return _hrv_skeleton(err["status"], day, _extra(err))
    if not isinstance(value, dict) or not value:
        return _hrv_skeleton("missing", day, {"reason": "no_data_returned"})
    summary = value.get("hrvSummary")
    if not isinstance(summary, dict) or not summary:
        return _hrv_skeleton("missing", day, {"reason": "hrvSummary_missing"})
    baseline_raw = summary.get("baseline") if isinstance(summary.get("baseline"), dict) else {}
    baseline = {
        "low_upper_ms": _num(baseline_raw.get("lowUpper")),
        "balanced_low_ms": _num(baseline_raw.get("balancedLow")),
        "balanced_upper_ms": _num(baseline_raw.get("balancedUpper")),
        "marker_value": _num(baseline_raw.get("markerValue")),
    }
    section = _hrv_skeleton("ok", day)
    section.update({
        "calendar_date": _optional_day(summary.get("calendarDate")),
        "last_night_avg_ms": _num(summary.get("lastNightAvg")),
        "last_night_5min_high_ms": _num(summary.get("lastNight5MinHigh")),
        "weekly_avg_ms": _num(summary.get("weeklyAvg")),
        "hrv_status": _text(summary.get("status")),
        "feedback_phrase": _text(summary.get("feedbackPhrase")),
        "baseline": baseline,
        "delta": _hrv_delta(
            summary.get("lastNightAvg"),
            baseline_raw.get("balancedLow"),
            baseline_raw.get("balancedUpper"),
            summary.get("weeklyAvg"),
        ),
    })
    missing = [
        name for name, key in (
            ("last_night_avg_ms", "last_night_avg_ms"),
            ("weekly_avg_ms", "weekly_avg_ms"),
        )
        if section[key] is None
    ]
    if baseline["balanced_low_ms"] is None:
        missing.append("baseline.balanced_low_ms")
    if baseline["balanced_upper_ms"] is None:
        missing.append("baseline.balanced_upper_ms")
    section["missing_fields"] = missing
    return section


def _extract_hrv_rows(payload: Any) -> tuple[list[dict[str, Any]], int, bool]:
    """Return (rows, unparsed_count, shape_recognized)."""
    if isinstance(payload, list):
        items, recognized = payload, True
    elif isinstance(payload, dict):
        recognized = False
        items = []
        for key in (
            "hrvSummaries", "summaries", "hrvSummaryList", "dailySummaries",
            "dailyHrvSummaries", "hrvData", "data", "results", "items",
        ):
            if isinstance(payload.get(key), list):
                items, recognized = payload[key], True
                break
        if not recognized and isinstance(payload.get("hrvSummary"), dict):
            items, recognized = [payload], True
        if not recognized:
            keyed = []
            for key, item in payload.items():
                if _optional_day(key) is not None and isinstance(item, dict):
                    keyed.append({"calendarDate": key, "hrvSummary": item})
            if keyed:
                items, recognized = keyed, True
    else:
        return [], 0, False

    rows: list[dict[str, Any]] = []
    unparsed = 0
    for item in items:
        if not isinstance(item, dict):
            unparsed += 1
            continue
        outer_date = _optional_day(_first_not_none(item.get("calendarDate"), item.get("date")))
        summary = item.get("hrvSummary") if isinstance(item.get("hrvSummary"), dict) else item
        row_date = _first_not_none(_optional_day(summary.get("calendarDate")), outer_date)
        if row_date is None:
            unparsed += 1
            continue
        baseline = summary.get("baseline") if isinstance(summary.get("baseline"), dict) else {}
        rows.append({
            "date": row_date,
            "last_night_avg_ms": _num(summary.get("lastNightAvg")),
            "weekly_avg_ms": _num(summary.get("weeklyAvg")),
            "hrv_status": _text(summary.get("status")),
            "baseline_balanced_low_ms": _num(baseline.get("balancedLow")),
            "baseline_balanced_upper_ms": _num(baseline.get("balancedUpper")),
        })
    return rows, unparsed, recognized


def _hrv_trend_skeleton(status: str, start: str, end: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "window_start": start,
        "window_end": end,
        "days_requested": TREND_DAYS,
        "days_with_data": 0,
        "rows": [],
        "summary": {
            "average_last_night_avg_ms": None,
            "latest_date": None,
            "latest_last_night_avg_ms": None,
            "latest_minus_average_ms": None,
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_hrv_trend(runner: _Runner, start: str, day: str) -> dict[str, Any]:
    value, err = runner.call("get_hrv_data_range", start, day)
    if err is not None:
        return _hrv_trend_skeleton(err["status"], start, day, _extra(err))
    if value is None or value == [] or value == {}:
        return _hrv_trend_skeleton("missing", start, day, {"reason": "no_data_returned"})
    rows_raw, unparsed, recognized = _extract_hrv_rows(value)
    if not recognized:
        return _hrv_trend_skeleton("missing", start, day, {"reason": "unrecognized_response_shape"})
    rows_by_date = {
        row["date"]: row for row in rows_raw if start <= row["date"] <= day
    }
    if not rows_by_date:
        return _hrv_trend_skeleton("missing", start, day, {"reason": "no_rows_in_window"})
    rows = [rows_by_date[key] for key in sorted(rows_by_date)]
    section = _hrv_trend_skeleton("ok", start, day)
    section["rows"] = rows
    section["days_with_data"] = len(rows)
    values = [row["last_night_avg_ms"] for row in rows if row["last_night_avg_ms"] is not None]
    average = round(sum(values) / len(values), 1) if values else None
    latest = rows[-1]
    latest_value = latest["last_night_avg_ms"]
    section["summary"] = {
        "average_last_night_avg_ms": average,
        "latest_date": latest["date"],
        "latest_last_night_avg_ms": latest_value,
        "latest_minus_average_ms": (
            round(latest_value - sum(values) / len(values), 1)
            if latest_value is not None and values else None
        ),
    }
    if unparsed:
        section["unparsed_row_count"] = unparsed
    return section


# ---------------------------------------------------------------------------
# Stats, RHR, stress
# ---------------------------------------------------------------------------

def _stats_skeleton(status: str, day: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "date": day,
        "calendar_date": None,
        "resting_heart_rate_bpm": None,
        "average_stress_level": None,
        "max_stress_level": None,
        "steps": None,
        "body_battery_summary": {
            "most_recent": None,
            "at_wake": None,
            "highest": None,
            "lowest": None,
            "charged": None,
            "drained": None,
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_stats(runner: _Runner, day: str) -> dict[str, Any]:
    value, err = runner.call("get_stats", day)
    if err is not None:
        return _stats_skeleton(err["status"], day, _extra(err))
    if not isinstance(value, dict) or not value:
        return _stats_skeleton("missing", day, {"reason": "no_data_returned"})
    section = _stats_skeleton("ok", day)
    section.update({
        "calendar_date": _optional_day(value.get("calendarDate")),
        "resting_heart_rate_bpm": _num(value.get("restingHeartRate")),
        "average_stress_level": _num(value.get("averageStressLevel")),
        "max_stress_level": _num(value.get("maxStressLevel")),
        "steps": _first_not_none(_num(value.get("totalSteps")), _num(value.get("steps"))),
        "body_battery_summary": {
            "most_recent": _num(value.get("bodyBatteryMostRecentValue")),
            "at_wake": _num(value.get("bodyBatteryAtWakeTime")),
            "highest": _num(value.get("bodyBatteryHighestValue")),
            "lowest": _num(value.get("bodyBatteryLowestValue")),
            "charged": _num(value.get("bodyBatteryChargedValue")),
            "drained": _num(value.get("bodyBatteryDrainedValue")),
        },
    })
    section["missing_fields"] = [
        name for name in ("resting_heart_rate_bpm", "average_stress_level", "max_stress_level")
        if section[name] is None
    ]
    return section


def _rhr_trend_skeleton(status: str, start: str, end: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "window_start": start,
        "window_end": end,
        "days_requested": TREND_DAYS,
        "days_with_data": 0,
        "rows": [],
        "summary": {
            "average_bpm": None,
            "min_bpm": None,
            "max_bpm": None,
            "latest_date": None,
            "latest_bpm": None,
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _extract_rhr_rows(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(payload, list):
        items, recognized = payload, True
    elif isinstance(payload, dict):
        items, recognized = [], False
        for key in ("restingHeartRates", "restingHeartRateList", "data", "results", "items"):
            if isinstance(payload.get(key), list):
                items, recognized = payload[key], True
                break
        if not recognized:
            all_metrics = payload.get("allMetrics")
            metrics_map = all_metrics.get("metricsMap") if isinstance(all_metrics, dict) else None
            if isinstance(metrics_map, dict):
                series = metrics_map.get("WELLNESS_RESTING_HEART_RATE")
                items, recognized = (series if isinstance(series, list) else []), True
        if not recognized and any(key in payload for key in ("calendarDate", "date")):
            items, recognized = [payload], True
    else:
        return [], False
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row_date = _optional_day(_first_not_none(item.get("calendarDate"), item.get("date")))
        bpm = _first_num(item, "value", "bpm", "restingHeartRate")
        if row_date is not None and bpm is not None:
            rows.append({"date": row_date, "bpm": bpm})
    return rows, recognized


def _build_rhr_trend(runner: _Runner, start: str, day: str) -> dict[str, Any]:
    value, err = runner.call("get_rhr_daily", start, day)
    if err is not None:
        return _rhr_trend_skeleton(err["status"], start, day, _extra(err))
    if value is None or value == [] or value == {}:
        return _rhr_trend_skeleton("missing", start, day, {"reason": "no_data_returned"})
    rows_raw, recognized = _extract_rhr_rows(value)
    if not recognized:
        return _rhr_trend_skeleton("missing", start, day, {"reason": "unrecognized_response_shape"})
    rows_by_date = {row["date"]: row for row in rows_raw if start <= row["date"] <= day}
    if not rows_by_date:
        return _rhr_trend_skeleton("missing", start, day, {"reason": "no_rows_in_window"})
    rows = [rows_by_date[key] for key in sorted(rows_by_date)]
    section = _rhr_trend_skeleton("ok", start, day)
    section["rows"] = rows
    section["days_with_data"] = len(rows)
    values = [row["bpm"] for row in rows]
    latest = rows[-1]
    section["summary"] = {
        "average_bpm": round(sum(values) / len(values), 1),
        "min_bpm": min(values),
        "max_bpm": max(values),
        "latest_date": latest["date"],
        "latest_bpm": latest["bpm"],
    }
    return section


def _build_rhr(
    stats: dict[str, Any], rhr_trend: dict[str, Any], sleep: dict[str, Any], day: str
) -> dict[str, Any]:
    stats_value = stats.get("resting_heart_rate_bpm") if stats.get("status") == "ok" else None
    sleep_value = sleep.get("resting_heart_rate_bpm") if sleep.get("status") == "ok" else None
    daily_value = None
    if rhr_trend.get("status") == "ok":
        for row in rhr_trend.get("rows", []):
            if row.get("date") == day:
                daily_value = row.get("bpm")
                break
    sources = {"stats": stats_value, "rhr_daily": daily_value, "sleep": sleep_value}
    primary = None
    source_name = None
    for key, key_source in (
        ("stats", "get_stats"),
        ("rhr_daily", "get_rhr_daily"),
        ("sleep", "get_sleep_data"),
    ):
        if sources[key] is not None:
            primary = sources[key]
            source_name = key_source
            break
    present = [value for value in sources.values() if value is not None]
    agree = None if len(present) < 2 else all(value == present[0] for value in present)
    trend_rows = rhr_trend.get("rows") or []
    latest_row = trend_rows[-1] if trend_rows else None
    section: dict[str, Any] = {
        "status": "missing",
        "date": day,
        "resting_heart_rate_bpm": primary,
        "source": source_name,
        "sources": sources,
        "sources_agree": agree,
        "trend_latest_date": latest_row.get("date") if isinstance(latest_row, dict) else None,
        "trend_latest_bpm": latest_row.get("bpm") if isinstance(latest_row, dict) else None,
        "missing_fields": [] if primary is not None else ["resting_heart_rate_bpm"],
    }
    if primary is not None:
        section["status"] = "ok"
        return section
    errors = [item for item in (stats, rhr_trend) if item.get("status") == "error"]
    if errors:
        section.update({"status": "error", "error_type": errors[0].get("error_type", "api_call_failed")})
        return section
    if stats.get("status") == "not_attempted" and rhr_trend.get("status") == "not_attempted":
        section.update({
            "status": "not_attempted",
            "reason": _first_not_none(stats.get("reason"), rhr_trend.get("reason")),
        })
        return section
    section.update({"status": "missing", "reason": "resting_heart_rate_unavailable"})
    return section


def _build_stress(stats: dict[str, Any], day: str) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": "missing",
        "date": day,
        "average_stress_level": None,
        "max_stress_level": None,
        "source": "get_stats",
        "missing_fields": [],
    }
    if stats.get("status") == "error":
        section.update({"status": "error", "error_type": stats.get("error_type", "api_call_failed")})
        return section
    if stats.get("status") == "not_attempted":
        section.update({"status": "not_attempted", "reason": stats.get("reason")})
        return section
    if stats.get("status") != "ok":
        section.update({"status": "missing", "reason": "stats_unavailable"})
        return section
    average = stats.get("average_stress_level")
    maximum = stats.get("max_stress_level")
    section["average_stress_level"] = average
    section["max_stress_level"] = maximum
    missing = [
        name for name, value in (
            ("average_stress_level", average), ("max_stress_level", maximum)
        ) if value is None
    ]
    section["missing_fields"] = missing
    if average is None and maximum is None:
        section.update({"status": "missing", "reason": "stress_fields_missing"})
    else:
        section["status"] = "ok"
    return section


def _build_stress_trend(runner: _Runner, day: str) -> dict[str, Any]:
    def skeleton(status: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        section: dict[str, Any] = {
            "status": status,
            "end_date": day,
            "weeks_requested": STRESS_TREND_WEEKS,
            "weeks_with_data": 0,
            "rows": [],
            "summary": {
                "average_stress_value": None,
                "latest_week_start": None,
                "latest_stress_value": None,
            },
            "missing_fields": [],
        }
        if extra:
            section.update(extra)
        return section

    value, err = runner.call("get_weekly_stress", day, STRESS_TREND_WEEKS)
    if err is not None:
        return skeleton(err["status"], _extra(err))
    if value is None or value == [] or value == {}:
        return skeleton("missing", {"reason": "no_data_returned"})
    items, recognized = _extract_named_rows(
        value, ("weeklyStress", "weeklyData", "data", "results", "items")
    )
    if not recognized:
        return skeleton("missing", {"reason": "unrecognized_response_shape"})
    rows_by_week: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        week_start = _optional_day(
            _first_not_none(item.get("calendarDate"), item.get("date"), item.get("weekStart"), item.get("week_start"))
        )
        if week_start is None or week_start > day:
            continue
        rows_by_week[week_start] = {
            "week_start": week_start,
            "stress_value": _first_num(item, "value", "stressValue", "stress_value"),
        }
    if not rows_by_week:
        return skeleton("missing", {"reason": "no_rows_in_window"})
    rows = [rows_by_week[key] for key in sorted(rows_by_week)]
    values = [row["stress_value"] for row in rows if row["stress_value"] is not None]
    if not values:
        return skeleton("missing", {
            "reason": "stress_values_missing",
            "rows": rows,
            "missing_fields": ["stress_value"],
        })
    latest_with_value = next(row for row in reversed(rows) if row["stress_value"] is not None)
    section = skeleton("ok")
    section["rows"] = rows
    section["weeks_with_data"] = len(values)
    section["summary"] = {
        "average_stress_value": round(sum(values) / len(values), 1),
        "latest_week_start": latest_with_value["week_start"],
        "latest_stress_value": latest_with_value["stress_value"],
    }
    return section


# ---------------------------------------------------------------------------
# Body Battery
# ---------------------------------------------------------------------------

def _battery_points(record: dict[str, Any]) -> list[tuple[int | float | None, int | float]]:
    for key in ("bodyBatteryValuesList", "bodyBatteryValuesArray"):
        raw_points = record.get(key)
        if not isinstance(raw_points, list):
            continue
        points: list[tuple[int | float | None, int | float]] = []
        for point in raw_points:
            timestamp = None
            value = None
            if isinstance(point, dict):
                timestamp = _first_num(point, "timestampGMT", "timestamp", "timestampLocal", "time")
                value = _first_num(point, "value", "level", "bodyBatteryLevel")
            elif isinstance(point, (list, tuple)) and len(point) >= 2:
                timestamp = _num(point[0])
                for candidate in point[1:]:
                    candidate_num = _num(candidate)
                    if candidate_num is not None:
                        value = candidate_num
                        break
            if value is not None:
                points.append((timestamp, value))
        if points:
            return points
    return []


def _parse_battery_record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict) or not record:
        return None
    date_str = _optional_day(_first_not_none(record.get("date"), record.get("calendarDate")))
    if date_str is None:
        start_dt = _ms_to_datetime(record.get("startTimestampGMT"))
        if start_dt is not None:
            date_str = start_dt.date().isoformat()
    if date_str is None:
        return None
    points = _battery_points(record)
    values = [value for _, value in points]
    current = _num(record.get("bodyBatteryMostRecentValue"))
    dated = [(timestamp, value) for timestamp, value in points if timestamp is not None]
    latest = max(dated, key=lambda item: item[0]) if dated else None
    if current is None and points:
        current = latest[1] if latest else points[-1][1]
    sample = _ms_to_datetime(latest[0]) if latest and latest[1] == current else None
    end = (_parse_clock(record.get("endTimestampGMT"), assume_tz=timezone.utc)
           or _ms_to_datetime(record.get("endTimestampGMT")))
    return {
        "date": date_str,
        "charged": _first_num(record, "charged", "chargedValue"),
        "drained": _first_num(record, "drained", "drainedValue"),
        "current": current,
        "last_sample_local": (_iso(sample) if sample and sample.date().isoformat() == date_str else None),
        "interval_end_local": _iso(end) if end else None,
        "min": min(values) if values else _first_num(record, "bodyBatteryLowestValue", "lowestValue"),
        "max": max(values) if values else _first_num(record, "bodyBatteryHighestValue", "highestValue"),
        "samples_count": len(points),
    }


def _battery_record_map(value: Any) -> tuple[dict[str, dict[str, Any]], bool]:
    if isinstance(value, dict):
        for key in ("bodyBatteryList", "bodyBatteryRecords", "data", "results", "items"):
            if isinstance(value.get(key), list):
                value = value[key]
                break
        else:
            if any(key in value for key in (
                "bodyBatteryValuesArray", "bodyBatteryValuesList", "charged", "chargedValue",
                "date", "startTimestampGMT", "bodyBatteryMostRecentValue",
            )):
                value = [value]
    if not isinstance(value, list):
        return {}, False
    records: dict[str, dict[str, Any]] = {}
    for raw in value:
        parsed = _parse_battery_record(raw)
        if parsed is not None:
            records[parsed["date"]] = parsed
    return records, True


def _body_battery_skeleton(
    status: str, day: str, stats: dict[str, Any], extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    summary = stats.get("body_battery_summary")
    section: dict[str, Any] = {
        "status": status,
        "date": day,
        "record_date": None,
        "record_matched": None,
        "charged": None,
        "drained": None,
        "current": None,
        "last_sample_local": None,
        "interval_end_local": None,
        "min": None,
        "max": None,
        "at_wake": None,
        "samples_count": None,
        "fallback_fields": [],
        "stats_summary": dict(summary) if isinstance(summary, dict) else {},
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_body_battery(
    value: Any, err: dict[str, Any] | None, stats: dict[str, Any], day: str
) -> dict[str, Any]:
    if err is not None:
        return _body_battery_skeleton(err["status"], day, stats, _extra(err))
    if value is None or value == [] or value == {}:
        return _body_battery_skeleton("missing", day, stats, {
            "reason": "no_data_returned", "record_matched": False,
        })
    records, recognized = _battery_record_map(value)
    if not recognized:
        return _body_battery_skeleton("missing", day, stats, {
            "reason": "unrecognized_response_shape", "record_matched": False,
        })
    row = records.get(day)
    if row is None:
        return _body_battery_skeleton("missing", day, stats, {
            "reason": "no_record_for_date", "record_matched": False,
        })
    summary = stats.get("body_battery_summary") if isinstance(stats.get("body_battery_summary"), dict) else {}
    fallback_fields: list[str] = []
    merged: dict[str, Any] = {}
    for field, row_key, stats_key in (
        ("charged", "charged", "charged"),
        ("drained", "drained", "drained"),
        ("current", "current", "most_recent"),
        ("min", "min", "lowest"),
        ("max", "max", "highest"),
    ):
        from_stats = summary.get(stats_key)
        merged[field] = _first_not_none(row.get(row_key), from_stats)
        if row.get(row_key) is None and from_stats is not None:
            fallback_fields.append(field)
    section = _body_battery_skeleton("ok", day, stats)
    section.update({
        "record_date": row["date"],
        "record_matched": True,
        "charged": merged["charged"],
        "drained": merged["drained"],
        "current": merged["current"],
        "last_sample_local": row["last_sample_local"],
        "interval_end_local": row["interval_end_local"],
        "min": merged["min"],
        "max": merged["max"],
        "at_wake": summary.get("at_wake"),
        "samples_count": row["samples_count"],
        "fallback_fields": fallback_fields,
    })
    section["missing_fields"] = [
        field for field in ("charged", "drained", "current") if merged[field] is None
    ]
    return section


def _battery_trend_skeleton(
    status: str, start: str, day: str, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "window_start": start,
        "window_end": day,
        "days_requested": TREND_DAYS,
        "days_with_data": 0,
        "rows": [],
        "summary": {
            "latest_date": None,
            "latest_current": None,
            "average_current": None,
            "average_charged": None,
            "average_drained": None,
        },
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_battery_trend(value: Any, err: dict[str, Any] | None, start: str, day: str) -> dict[str, Any]:
    if err is not None:
        return _battery_trend_skeleton(err["status"], start, day, _extra(err))
    if value is None or value == [] or value == {}:
        return _battery_trend_skeleton("missing", start, day, {"reason": "no_data_returned"})
    records, recognized = _battery_record_map(value)
    if not recognized:
        return _battery_trend_skeleton("missing", start, day, {"reason": "unrecognized_response_shape"})
    rows = [records[key] for key in sorted(records) if start <= key <= day]
    if not rows:
        return _battery_trend_skeleton("missing", start, day, {"reason": "no_dated_records_in_window"})
    section = _battery_trend_skeleton("ok", start, day)
    section["rows"] = rows
    section["days_with_data"] = len(rows)

    def average(field: str) -> float | None:
        values = [row[field] for row in rows if row.get(field) is not None]
        return round(sum(values) / len(values), 1) if values else None

    latest = rows[-1]
    section["summary"] = {
        "latest_date": latest["date"],
        "latest_current": latest["current"],
        "average_current": average("current"),
        "average_charged": average("charged"),
        "average_drained": average("drained"),
    }
    return section


# ---------------------------------------------------------------------------
# Training load and last sync
# ---------------------------------------------------------------------------

def _training_load_skeleton(status: str, day: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "status": status,
        "date": day,
        "calendar_date": None,
        "reporting_device_id": None,
        "reporting_device_name": None,
        "selection_basis": None,
        "available_device_ids": [],
        "primary_device_id": None,
        "training_status": None,
        "training_status_feedback": None,
        "sport": None,
        "fitness_trend": None,
        "acute_load": None,
        "chronic_load": None,
        "acwr": None,
        "acwr_status": None,
        "acwr_percent": None,
        "optimal_chronic_load_min": None,
        "optimal_chronic_load_max": None,
        "vo2_max": None,
        "vo2_max_precise": None,
        "missing_fields": [],
    }
    if extra:
        section.update(extra)
    return section


def _build_training_load(runner: _Runner, day: str) -> dict[str, Any]:
    value, err = runner.call("get_training_status", day)
    if err is not None:
        return _training_load_skeleton(err["status"], day, _extra(err))
    if not isinstance(value, dict) or not value:
        return _training_load_skeleton("missing", day, {"reason": "no_data_returned"})
    recent = value.get("mostRecentTrainingStatus")
    latest = recent.get("latestTrainingStatusData") if isinstance(recent, dict) else None
    entries: list[tuple[Any, dict[str, Any]]] = []
    if isinstance(latest, dict):
        entries = [
            (key, data) for key, data in latest.items()
            if isinstance(data, dict) and data
        ]
    if not entries:
        return _training_load_skeleton("missing", day, {"reason": "latestTrainingStatusData_missing"})
    available_ids: list[int | str] = []
    for key, data in entries:
        entry_id = _identifier(data.get("deviceId")) or _identifier(key)
        if entry_id is not None and entry_id not in available_ids:
            available_ids.append(entry_id)

    selected: tuple[Any, dict[str, Any]] | None = None
    selection_basis: str | None = None
    device_meta: dict[str, Any] | None = None
    lookup_error: dict[str, Any] | None = None
    primary_device_id: int | str | None = None
    flagged = [(key, data) for key, data in entries if data.get("primaryTrainingDevice") is True]
    if len(flagged) == 1:
        selected, selection_basis = flagged[0], "primary_training_device_flag"
    elif len(flagged) == 0 and len(entries) == 1:
        selected, selection_basis = entries[0], "only_device_record"
    elif len(flagged) == 0:
        devices_value, devices_err = runner.call("get_devices")
        if devices_err is not None:
            lookup_error = devices_err
        else:
            device_list = devices_value
            if isinstance(device_list, dict) and isinstance(device_list.get("devices"), list):
                device_list = device_list["devices"]
            if isinstance(device_list, list):
                primary_device = next(
                    (
                        device for device in device_list
                        if isinstance(device, dict) and device.get("primaryDevice") is True
                    ),
                    None,
                )
                if primary_device is not None:
                    primary_device_id = _identifier(primary_device.get("deviceId"))
                    if primary_device_id is not None:
                        for key, data in entries:
                            entry_id = _identifier(data.get("deviceId")) or _identifier(key)
                            if entry_id is not None and str(entry_id) == str(primary_device_id):
                                selected = (key, data)
                                selection_basis = "devices_primary_device_flag"
                                device_meta = primary_device
                                break

    if selected is None:
        if (
            lookup_error is not None
            and lookup_error.get("status") == "error"
            and runner.abort_reason == lookup_error.get("error_type")
        ):
            return _training_load_skeleton("error", day, {
                "error_type": lookup_error.get("error_type", "api_call_failed"),
                "reason": "primary_device_lookup_failed",
                "available_device_ids": available_ids,
                "primary_device_id": primary_device_id,
            })
        extra: dict[str, Any] = {
            "reason": (
                "multiple_primary_training_device_flags"
                if len(flagged) > 1
                else "multiple_device_records_without_unique_primary"
            ),
            "available_device_ids": available_ids,
            "primary_device_id": primary_device_id,
        }
        if lookup_error is not None:
            extra["devices_lookup_error"] = _first_not_none(
                lookup_error.get("error_type"), lookup_error.get("status")
            )
        return _training_load_skeleton("ambiguous_device", day, extra)

    selected_key, data = selected
    selected_id = _identifier(data.get("deviceId")) or _identifier(selected_key)
    # No extra device request is made for a single record, so its name stays null.
    device_name = None
    if isinstance(device_meta, dict):
        device_name = _first_text(device_meta, "displayName", "productDisplayName")
    dto = data.get("acuteTrainingLoadDTO")
    dto = dto if isinstance(dto, dict) else {}
    section = _training_load_skeleton("ok", day)
    section.update({
        "calendar_date": _optional_day(data.get("calendarDate")),
        "reporting_device_id": selected_id,
        "reporting_device_name": device_name,
        "selection_basis": selection_basis,
        "available_device_ids": available_ids,
        "primary_device_id": primary_device_id,
        "training_status": _text(data.get("trainingStatus")),
        "training_status_feedback": _text(data.get("trainingStatusFeedbackPhrase")),
        "sport": _text(data.get("sport")),
        "fitness_trend": _text(data.get("fitnessTrend")),
        "acute_load": _num(dto.get("dailyTrainingLoadAcute")),
        "chronic_load": _num(dto.get("dailyTrainingLoadChronic")),
        "acwr": _num(dto.get("dailyAcuteChronicWorkloadRatio")),
        "acwr_status": _text(dto.get("acwrStatus")),
        "acwr_percent": _num(dto.get("acwrPercent")),
        "optimal_chronic_load_min": _num(dto.get("minTrainingLoadChronic")),
        "optimal_chronic_load_max": _num(dto.get("maxTrainingLoadChronic")),
    })
    vo2_block = value.get("mostRecentVO2Max")
    generic = vo2_block.get("generic") if isinstance(vo2_block, dict) else None
    if isinstance(generic, dict):
        section["vo2_max"] = _num(generic.get("vo2MaxValue"))
        section["vo2_max_precise"] = _num(generic.get("vo2MaxPreciseValue"))
    section["missing_fields"] = [
        field for field in ("acute_load", "chronic_load", "acwr")
        if section[field] is None
    ]
    if section["acute_load"] is None or section["chronic_load"] is None:
        section["status"] = "partial"
        section["reason"] = "acute_or_chronic_load_missing"
    return section


def _build_last_sync(runner: _Runner) -> dict[str, Any]:
    value, err = runner.call("get_device_last_used")
    skeleton: dict[str, Any] = {
        "status": "ok",
        "timestamp_local": None,
        "timestamp_utc": None,
        "epoch_ms": None,
        "device_name": None,
        "device_id": None,
        "source": "get_device_last_used.lastUsedDeviceUploadTime",
        "semantics": (
            "Garmin last-used device upload time (lastUsedDeviceUploadTime); "
            "not the local snapshot run time and not proof that every section synced."
        ),
        "missing_fields": ["lastUsedDeviceUploadTime"],
    }
    if err is not None:
        skeleton.update(_extra(err))
        skeleton["status"] = err["status"]
        return skeleton
    if not isinstance(value, dict) or not value:
        skeleton.update({"status": "missing", "reason": "no_data_returned"})
        return skeleton
    skeleton["device_name"] = _text(value.get("lastUsedDeviceName"))
    skeleton["device_id"] = _identifier(value.get("userDeviceId"))
    raw_ms = value.get("lastUsedDeviceUploadTime")
    dt = _ms_to_datetime(raw_ms)
    if dt is None:
        skeleton.update({
            "status": "missing",
            "reason": (
                "lastUsedDeviceUploadTime_unavailable"
                if raw_ms is None else "invalid_lastUsedDeviceUploadTime"
            ),
        })
        return skeleton
    skeleton.update({
        "status": "ok",
        "timestamp_local": dt.isoformat(timespec="seconds"),
        "timestamp_utc": dt.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "epoch_ms": _num(raw_ms),
        "missing_fields": [],
    })
    return skeleton


# ---------------------------------------------------------------------------
# Activities and running km
# ---------------------------------------------------------------------------

def _activity_start_dt(raw: dict[str, Any]) -> datetime | None:
    dt = None
    if raw.get("startTimeGMT") is not None:
        dt = _parse_clock(raw.get("startTimeGMT"), assume_tz=timezone.utc)
    if dt is None and raw.get("startTimeLocal") is not None:
        dt = _parse_clock(raw.get("startTimeLocal"), assume_tz=TZ)
    if dt is None:
        dt = _ms_to_datetime(raw.get("startTimestampGMT"))
    if dt is None:
        dt = _ms_to_datetime(raw.get("beginTimestamp"))
    return dt.astimezone(TZ) if dt is not None else None


def _is_running(type_key: str | None, parent_type_id: int | float | None) -> bool:
    if isinstance(type_key, str):
        key = type_key.strip().lower()
        if key in RUNNING_TYPE_KEYS or "running" in key or key.endswith("_run"):
            return True
        return False
    return _num(parent_type_id) == RUNNING_PARENT_TYPE_ID


def _activity_key(raw: dict[str, Any]) -> tuple[Any, ...]:
    activity_id = _identifier(raw.get("activityId"))
    if activity_id is not None:
        return ("id", str(activity_id))
    activity_type = raw.get("activityType")
    if isinstance(activity_type, dict):
        activity_type = activity_type.get("typeKey")
    return (
        "fields",
        str(raw.get("startTimeGMT") or raw.get("startTimeLocal") or raw.get("startTimestampGMT") or ""),
        str(activity_type),
        str(raw.get("distance")),
        str(raw.get("duration")),
    )


def _parse_activity(raw: dict[str, Any]) -> dict[str, Any]:
    activity_type = raw.get("activityType")
    type_key = None
    parent_type_id = None
    if isinstance(activity_type, dict):
        type_key = _text(activity_type.get("typeKey"))
        parent_type_id = _num(activity_type.get("parentTypeId"))
    elif isinstance(activity_type, str):
        type_key = _text(activity_type)
    start_dt = _activity_start_dt(raw)
    distance_m = _num(raw.get("distance"))
    running = _is_running(type_key, parent_type_id)
    item = {
        "activity_id": _identifier(raw.get("activityId")),
        "name": _text(raw.get("activityName")),
        "type_key": type_key,
        "parent_type_id": _identifier(parent_type_id),
        "start_time_local": _iso(start_dt) if start_dt is not None else None,
        "distance_km": round(distance_m / 1000.0, 3) if distance_m is not None else None,
        "duration_seconds": _num(raw.get("duration")),
        "moving_duration_seconds": _num(raw.get("movingDuration")),
        "average_hr_bpm": _num(raw.get("averageHR")),
        "max_hr_bpm": _num(raw.get("maxHR")),
        "activity_training_load": _num(raw.get("activityTrainingLoad")),
        "aerobic_training_effect": _num(raw.get("aerobicTrainingEffect")),
        "anaerobic_training_effect": _num(raw.get("anaerobicTrainingEffect")),
        "is_running": running,
    }
    return {"item": item, "start_dt": start_dt, "distance_m": distance_m, "is_running": running}


def _as_activity_page(value: Any) -> list[Any] | None:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("activities", "activityList", "data", "results", "items"):
            if isinstance(value.get(key), list):
                return value[key]
    return None


def _fetch_activities(runner: _Runner, day: date) -> dict[str, Any]:
    day_start = _day_start(day)
    fetch_start = day_start - timedelta(days=27)
    fetch_end = day_start + timedelta(days=1)
    page_size = ACTIVITY_PAGE_SIZE
    max_pages = MAX_ACTIVITY_PAGES
    result: dict[str, Any] = {
        "status": "ok",
        "usable": True,
        "error_type": None,
        "reason": None,
        "pages_fetched": 0,
        "page_size": page_size,
        "max_pages": max_pages,
        "truncated": False,
        "stop_reason": None,
        "fetch_window_start": _iso(fetch_start),
        "fetch_window_end_exclusive": _iso(fetch_end),
        "raw_record_count": 0,
        "unique_record_count": 0,
        "duplicate_count": 0,
        "undated_count": 0,
        "outside_window_count": 0,
        "malformed_count": 0,
        "oldest_dated_start": None,
        "parsed": [],
    }
    seen: set[tuple[Any, ...]] = set()
    start = 0
    while True:
        page, err = runner.call("get_activities", start, page_size)
        if err is not None:
            if err["status"] == "not_attempted":
                result.update({
                    "status": "not_attempted",
                    "usable": False,
                    "reason": err.get("reason"),
                    "stop_reason": "not_attempted",
                })
            elif result["pages_fetched"] == 0:
                result.update({
                    "status": "error",
                    "usable": False,
                    "error_type": err.get("error_type", "api_call_failed"),
                    "stop_reason": "error_on_first_page",
                })
            else:
                result.update({
                    "status": "partial",
                    "truncated": True,
                    "error_type": err.get("error_type", "api_call_failed"),
                    "stop_reason": "error_after_partial_pages",
                })
            break
        page_items = _as_activity_page(page)
        if page_items is None:
            if result["pages_fetched"] == 0:
                result.update({
                    "status": "missing",
                    "usable": False,
                    "reason": "unexpected_response_shape",
                    "stop_reason": "unexpected_response_shape",
                })
            else:
                result.update({
                    "status": "partial",
                    "truncated": True,
                    "reason": "unexpected_response_shape",
                    "stop_reason": "unexpected_response_shape",
                })
            break
        result["pages_fetched"] += 1
        result["raw_record_count"] += len(page_items)
        new_count = 0
        reached_older = False
        for raw in page_items:
            if not isinstance(raw, dict):
                result["malformed_count"] += 1
                continue
            key = _activity_key(raw)
            if key in seen:
                result["duplicate_count"] += 1
                continue
            seen.add(key)
            parsed = _parse_activity(raw)
            dt = parsed["start_dt"]
            if dt is None:
                result["undated_count"] += 1
            else:
                if result["oldest_dated_start"] is None or dt < result["oldest_dated_start"]:
                    result["oldest_dated_start"] = dt
                if dt < fetch_start:
                    reached_older = True
                if not (fetch_start <= dt < fetch_end):
                    result["outside_window_count"] += 1
            result["parsed"].append(parsed)
            result["unique_record_count"] += 1
            new_count += 1
        if len(page_items) < page_size:
            result["stop_reason"] = (
                "empty_page" if len(page_items) == 0 and result["pages_fetched"] == 1 else "last_page"
            )
            break
        if new_count == 0:
            result.update({
                "status": "partial",
                "truncated": True,
                "stop_reason": "no_new_activities",
            })
            break
        if reached_older:
            result["stop_reason"] = "older_than_fetch_window"
            break
        if result["pages_fetched"] >= max_pages:
            result.update({
                "status": "partial",
                "truncated": True,
                "stop_reason": "max_pages_reached",
            })
            break
        start += page_size
    return result


def _build_activity_sections(
    fetch: dict[str, Any], day: date, reference_end: datetime
) -> tuple[dict[str, Any], dict[str, Any]]:
    day_start = _day_start(day)
    end = day_start + timedelta(days=1)
    w72 = (reference_end - timedelta(hours=72), reference_end)
    w7 = (day_start - timedelta(days=6), end)
    w28 = (day_start - timedelta(days=27), end)
    usable = fetch["usable"]
    parsed = fetch["parsed"] if usable else []

    def complete_for(window_start: datetime) -> bool:
        if not usable:
            return False
        if not fetch["truncated"]:
            return True
        oldest = fetch["oldest_dated_start"]
        return oldest is not None and oldest < window_start

    def fetch_extra() -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if fetch.get("error_type") is not None:
            extra["error_type"] = fetch["error_type"]
        if fetch.get("reason") is not None:
            extra["reason"] = fetch["reason"]
        return extra

    if not usable:
        activities_72h: dict[str, Any] = {
            "status": fetch["status"],
            **fetch_extra(),
            "window_start": _iso(w72[0]),
            "window_end_exclusive": _iso(w72[1]),
            "window_hours": 72,
            "complete": False,
            "count": None,
            "run_count": None,
            "total_distance_km": None,
            "total_duration_minutes": None,
            "missing_distance_count": None,
            "missing_fields": [],
            "items": [],
        }
    else:
        items_72h = sorted(
            (
                item for item in parsed
                if item["start_dt"] is not None and w72[0] <= item["start_dt"] < w72[1]
            ),
            key=lambda item: (item["start_dt"], str(item["item"]["activity_id"] or "")),
            reverse=True,
        )
        missing_distance = sum(1 for item in items_72h if item["distance_m"] is None)
        known_meters = sum(item["distance_m"] for item in items_72h if item["distance_m"] is not None)
        durations = [
            item["item"]["duration_seconds"] for item in items_72h
            if item["item"]["duration_seconds"] is not None
        ]
        complete = complete_for(w72[0])
        activities_72h = {
            "status": "ok" if complete and missing_distance == 0 else "partial",
            "window_start": _iso(w72[0]),
            "window_end_exclusive": _iso(w72[1]),
            "window_hours": 72,
            "complete": complete,
            "count": len(items_72h),
            "run_count": sum(1 for item in items_72h if item["is_running"]),
            "total_distance_km": round(known_meters / 1000.0, 2),
            "total_duration_minutes": round(sum(durations) / 60.0, 1) if durations else 0.0,
            "missing_distance_count": missing_distance,
            "missing_fields": ["distance"] if missing_distance else [],
            "items": [dict(item["item"]) for item in items_72h],
        }

    def running_window(window_start: datetime, days: int) -> dict[str, Any]:
        base = {
            "window_start": _iso(window_start),
            "window_end_exclusive": _iso(end),
            "window_days": days,
        }
        if not usable:
            return {
                "status": fetch["status"],
                **fetch_extra(),
                **base,
                "distance_km": None,
                "run_count": None,
                "missing_distance_run_count": None,
                "distance_complete": False,
                "complete": False,
                "missing_fields": [],
            }
        runs = [
            item for item in parsed
            if item["start_dt"] is not None
            and window_start <= item["start_dt"] < end
            and item["is_running"]
        ]
        missing = sum(1 for item in runs if item["distance_m"] is None)
        known_meters = sum(item["distance_m"] for item in runs if item["distance_m"] is not None)
        complete = complete_for(window_start)
        return {
            "status": "ok" if complete and missing == 0 else "partial",
            **base,
            "distance_km": round(known_meters / 1000.0, 2),
            "run_count": len(runs),
            "missing_distance_run_count": missing,
            "distance_complete": missing == 0,
            "complete": complete,
            "missing_fields": ["distance"] if missing else [],
        }

    running_km = {"7d": running_window(w7[0], 7), "28d": running_window(w28[0], 28)}
    return activities_72h, running_km


def _activity_fetch_metadata(fetch: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "status", "error_type", "reason", "pages_fetched", "page_size", "max_pages",
        "truncated", "stop_reason", "fetch_window_start", "fetch_window_end_exclusive",
        "raw_record_count", "unique_record_count", "duplicate_count", "undated_count",
        "outside_window_count", "malformed_count",
    )
    return {key: fetch[key] for key in keys if fetch.get(key) is not None}


# ---------------------------------------------------------------------------
# Snapshot assembly and MCP registration
# ---------------------------------------------------------------------------

def _section_states(
    sleep: dict[str, Any], hrv: dict[str, Any], rhr: dict[str, Any], stats: dict[str, Any],
    stress: dict[str, Any], body_battery: dict[str, Any], training_load: dict[str, Any],
    last_sync: dict[str, Any], activities_72h: dict[str, Any], running_km: dict[str, Any],
    sleep_trend: dict[str, Any], hrv_trend: dict[str, Any], rhr_trend: dict[str, Any],
    stress_trend: dict[str, Any], battery_trend: dict[str, Any],
) -> dict[str, str]:
    return {
        "sleep": sleep["status"],
        "hrv": hrv["status"],
        "rhr": rhr["status"],
        "stats": stats["status"],
        "stress": stress["status"],
        "body_battery": body_battery["status"],
        "training_load": training_load["status"],
        "last_sync": last_sync["status"],
        "activities_72h": activities_72h["status"],
        "running_km_7d": running_km["7d"]["status"],
        "running_km_28d": running_km["28d"]["status"],
        "sleep_trend_7d": sleep_trend["status"],
        "hrv_trend_7d": hrv_trend["status"],
        "rhr_trend_7d": rhr_trend["status"],
        "stress_trend_4w": stress_trend["status"],
        "battery_trend_7d": battery_trend["status"],
    }


def _pick(data, names):
    return {key: data[key] for key in names.split() if key in data}


def _summary(data):
    """Remove per-day rows, workflow diagnostics and identifying fields."""
    compact = _pick(data, "status error_type tool schema_version snapshot_date timezone "
                    "captured_at_local is_current_day request_count section_states")
    common = "status error_type reason calendar_date missing_fields "
    fields = {
        "last_sync": "timestamp_local",
        "sleep": "stages sleep_start_local sleep_end_local awake_count avg_sleep_stress",
        "hrv": "last_night_avg_ms weekly_avg_ms hrv_status baseline delta",
        "rhr": "resting_heart_rate_bpm source sources_agree",
        "stress": "average_stress_level max_stress_level",
        "body_battery": "at_wake current last_sample_local interval_end_local min max charged drained record_matched fallback_fields",
        "training_load": "acute_load chronic_load acwr acwr_status vo2_max selection_basis",
        "activities_72h": "complete count run_count total_distance_km total_duration_minutes "
                          "missing_distance_count window_start window_end_exclusive",
    }
    for key, names in fields.items():
        if key in data:
            compact[key] = _pick(data[key], common + names)
    compact["sleep"]["scores"] = _pick(data["sleep"]["scores"], "overall qualifier")
    if "running_km" in data:
        compact["running_km"] = data["running_km"]
    if "trends" in data:
        compact["trends"] = {
            key: _pick(value, common + "window_start window_end days_requested days_with_data "
                       "end_date weeks_requested weeks_with_data summary")
            for key, value in data["trends"].items()
        }
    return compact


def _wellness(runner, day, sleep, metadata):
    hrv = _build_hrv(runner, day)
    stats = _build_stats(runner, day)
    for section in (sleep, hrv, stats):
        if section.get("calendar_date") not in (None, day):
            return {**metadata, "status": "error", "error_type": "date_mismatch",
                    "request_count": len(runner.requests)}
    rhr = _build_rhr(stats, {"status": "not_attempted"}, sleep, day)
    battery, error = runner.call("get_body_battery", day, day)
    sections = {
        "sleep": sleep, "hrv": hrv, "rhr": rhr, "stress": _build_stress(stats, day),
        "body_battery": _build_body_battery(battery, error, stats, day),
        "last_sync": _build_last_sync(runner),
    }
    states = {key: value["status"] for key, value in sections.items()}
    states["stats"] = stats["status"]
    usable = any(states[k] in ("ok", "partial") for k in sections if k != "last_sync")
    if runner.abort_reason or (not usable and "error" in states.values()):
        status = "error"
    elif not usable:
        status = "missing"
    elif all(s == "ok" for s in states.values()) and not any(s.get("missing_fields") for s in sections.values()):
        status = "ok"
    else:
        status = "partial"
    error_type = runner.abort_reason
    if status == "error" and not error_type:
        error_type = next((s["error_type"] for s in (*sections.values(), stats)
                           if s.get("error_type")), "api_call_failed")
    return _summary({**metadata, **sections, "section_states": states, "status": status,
                     "error_type": error_type, "request_count": len(runner.requests)})


def build_daily_training_snapshot(
    client: Any, date_value: str | None = None, *, now: datetime | None = None,
    view: Literal["full", "summary", "wellness"] = "full",
) -> dict[str, Any]:
    """Build the JSON-serializable snapshot for one UTC+08:00 calendar day."""
    current = now or datetime.now(TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TZ)
    current = current.astimezone(TZ)
    today = current.date()
    captured_local = current.isoformat(timespec="seconds")

    base_error: dict[str, Any] = {
        "status": "error",
        "error_type": None,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "snapshot_date": date_value if isinstance(date_value, str) else None,
        "timezone": TIMEZONE,
        "captured_at_local": captured_local,
        "request_count": 0,
        "requests": [],
    }
    if date_value is None:
        day = today
    else:
        try:
            day = _parse_day_strict(date_value)
        except ValueError as exc:
            return {**base_error, "error_type": str(exc)}
        if day > today:
            return {**base_error, "error_type": "future_date_not_allowed", "today_local": today.isoformat()}

    day_str = day.isoformat()
    if view not in ("full", "summary", "wellness"):
        raise ValueError("unknown view")
    runner = _Runner(client)

    sleep = _build_sleep(runner, day_str)
    if view == "wellness":
        return {**_wellness(runner, day_str, sleep, {
            "snapshot_date": day_str, "timezone": TIMEZONE, "captured_at_local": captured_local,
            "is_current_day": day == today, "tool": TOOL_NAME, "schema_version": SCHEMA_VERSION,
        }), "view": view}
    start7 = (day - timedelta(days=TREND_DAYS - 1)).isoformat()
    sleep_trend = _build_sleep_trend(runner, start7, day_str)
    hrv = _build_hrv(runner, day_str)
    hrv_trend = _build_hrv_trend(runner, start7, day_str)
    rhr_trend = _build_rhr_trend(runner, start7, day_str)
    stats = _build_stats(runner, day_str)
    if any(s.get("calendar_date") not in (None, day_str) for s in (sleep, hrv, stats)):
        return {**base_error, "snapshot_date": day_str, "error_type": "date_mismatch",
                "request_count": len(runner.requests),
                "requests": runner.requests if view == "full" else []}
    battery_value, battery_error = runner.call("get_body_battery", start7, day_str)
    body_battery = _build_body_battery(battery_value, battery_error, stats, day_str)
    battery_trend = _build_battery_trend(battery_value, battery_error, start7, day_str)
    stress = _build_stress(stats, day_str)
    stress_trend = _build_stress_trend(runner, day_str)
    training_load = _build_training_load(runner, day_str)
    last_sync = _build_last_sync(runner)
    activity_fetch = _fetch_activities(runner, day)
    reference_end = current if day == today else _day_start(day) + timedelta(days=1)
    activities_72h, running_km = _build_activity_sections(activity_fetch, day, reference_end)
    rhr = _build_rhr(stats, rhr_trend, sleep, day_str)

    section_states = _section_states(
        sleep, hrv, rhr, stats, stress, body_battery, training_load, last_sync,
        activities_72h, running_km, sleep_trend, hrv_trend, rhr_trend, stress_trend,
        battery_trend,
    )
    missing_sections = [name for name, state in section_states.items() if state == "missing"]
    error_objects = {
        "sleep": sleep,
        "hrv": hrv,
        "rhr": rhr,
        "stats": stats,
        "stress": stress,
        "body_battery": body_battery,
        "training_load": training_load,
        "last_sync": last_sync,
        "activities_72h": activities_72h,
        "running_km_7d": running_km["7d"],
        "running_km_28d": running_km["28d"],
        "sleep_trend_7d": sleep_trend,
        "hrv_trend_7d": hrv_trend,
        "rhr_trend_7d": rhr_trend,
        "stress_trend_4w": stress_trend,
        "battery_trend_7d": battery_trend,
    }
    error_sections = {
        name: error_objects[name].get("error_type", "api_call_failed")
        for name, state in section_states.items() if state == "error"
    }
    partial_sections = [
        name for name, state in section_states.items()
        if state in ("partial", "ambiguous_device")
    ]
    not_attempted_sections = [
        name for name, state in section_states.items() if state == "not_attempted"
    ]

    states = list(section_states.values())
    usable = any(state in ("ok", "partial") for state in states)
    top_error: str | None = None
    if runner.abort_reason is not None:
        top_status = "error"
        top_error = runner.abort_reason
    elif all(state == "ok" for state in states):
        top_status = "ok"
    elif usable:
        top_status = "partial"
    elif any(state == "error" for state in states):
        top_status = "error"
        top_error = next(
            (error_sections[name] for name in section_states if name in error_sections),
            "api_call_failed",
        )
    elif any(state == "ambiguous_device" for state in states):
        top_status = "partial"
    elif any(state == "missing" for state in states):
        top_status = "missing"
    else:
        top_status = "error"
        top_error = "no_sections_attempted"

    result = {
        "status": top_status,
        "error_type": top_error,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "snapshot_date": day_str,
        "timezone": TIMEZONE,
        "captured_at_local": captured_local,
        "captured_at_utc": current.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "is_current_day": day == today,
        "last_sync": last_sync,
        "sleep": sleep,
        "hrv": hrv,
        "rhr": rhr,
        "stats": stats,
        "stress": stress,
        "body_battery": body_battery,
        "training_load": training_load,
        "activities_72h": activities_72h,
        "running_km": running_km,
        "activity_fetch": _activity_fetch_metadata(activity_fetch),
        "trends": {
            "sleep_7d": sleep_trend,
            "hrv_7d": hrv_trend,
            "rhr_7d": rhr_trend,
            "stress_4w": stress_trend,
            "battery_7d": battery_trend,
        },
        "section_states": section_states,
        "missing_sections": missing_sections,
        "error_sections": error_sections,
        "partial_sections": partial_sections,
        "not_attempted_sections": not_attempted_sections,
        "request_count": len(runner.requests),
        "requests": runner.requests,
        "request_budget": {
            "fixed_endpoints": FIXED_ENDPOINT_COUNT,
            "activity_page_size": ACTIVITY_PAGE_SIZE,
            "max_activity_pages": MAX_ACTIVITY_PAGES,
            "optional_device_lookup": OPTIONAL_DEVICE_LOOKUP_COUNT,
            "max_requests": FIXED_ENDPOINT_COUNT + MAX_ACTIVITY_PAGES + OPTIONAL_DEVICE_LOOKUP_COUNT,
        },
        "notes": NOTES,
    }
    return {**_summary(result), "view": view} if view == "summary" else result


def register(app: Any, client: Callable[[], Any]) -> Any:
    """Register ``get_daily_training_snapshot`` on a raw FastMCP app.

    ``client`` is a zero-argument callable returning an authenticated Garmin
    client. It is called lazily once per tool invocation; this module never
    logs in, reads tokens or stores credentials.
    """

    @app.tool(structured_output=False)
    def get_daily_training_snapshot(date: str | None = None,
                                    view: Literal["full", "summary", "wellness"] = "full") -> str:
        """一次查多项体征。Date YYYY-MM-DD, default today UTC+08. Choose one view:
        wellness: sleep, HRV/baseline, RHR, stress, Body Battery and last upload only.
        Body Battery current is timed by last_sample_local only; interval_end_local is coverage.
        summary: adds training load, 72h totals, 7d/28d running km and trend summaries.
        full (compatibility default): also includes activity items, daily rows and request log.
        Avoid fetching the same fields again. Missing is not zero. Upload time is device-wide.
        """
        error_base = {
            "status": "error",
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "timezone": TIMEZONE,
        }
        try:
            garmin = client()
        except Exception as exc:
            error_type, _ = _classify_error(exc)
            return _dump({
                **error_base,
                "error_type": "client_initialization_failed",
                "cause": error_type,
            })
        if garmin is None:
            return _dump({**error_base, "error_type": "client_unavailable"})
        try:
            return _dump(build_daily_training_snapshot(garmin, date, view=view))
        except Exception as exc:
            return _dump({
                **error_base,
                "error_type": "snapshot_internal_error",
                "exception": type(exc).__name__,
            })

    return app


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

"""Append-only archival of date-scoped Garmin health API responses."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .original import GARMIN_ROOT, sha, store

TZ = timezone(timedelta(hours=8))
MAX_DAYS = 31
DATA_DIRNAME = "MCP健康原始数据"

# These correspond only to endpoints already registered by 启动服务.py.
# get_stats carries daily RHR, stress, Body Battery, SpO2 and respiration
# summary fields; detailed all-day HR/stress/respiration endpoints are not
# registered and are deliberately not called here.
DAILY_ENDPOINTS = (
    ("sleep_data", "get_sleep_data", ("dailySleepDTO", "sleepLevels")),
    ("hrv_data", "get_hrv_data", ("hrvSummary", "hrvReadings")),
    ("stats", "get_stats", ("calendarDate", "restingHeartRate", "averageStressLevel")),
    ("rhr_day", "get_rhr_day", ("allMetrics", "groupedMetrics")),
)
BODY_BATTERY_FIELDS = ("date", "charged", "drained", "bodyBatteryActivityEvent")
SENSITIVE_KEY_PARTS = (
    "password", "passwd", "authorization", "cookie", "credential", "secret",
    "accesstoken", "refreshtoken", "idtoken", "email",
)


class CredentialFieldDetected(ValueError):
    pass


def _parse_day(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError("date_must_be_YYYY-MM-DD")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("date_must_be_YYYY-MM-DD") from exc
    if result.isoformat() != value:
        raise ValueError("date_must_be_YYYY-MM-DD")
    return result


def _safe_tree(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if any(part in normalized for part in SENSITIVE_KEY_PARTS):
                raise CredentialFieldDetected("credential_field_detected")
            _safe_tree(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _safe_tree(item)


def _json_bytes(value: Any) -> bytes:
    def default(item: Any) -> str:
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        raise TypeError(f"unsupported_json_type:{type(item).__name__}")

    return (json.dumps(
        value, ensure_ascii=False, indent=2, allow_nan=False, default=default
    ) + "\n").encode("utf-8")


def _write_json(root: Path, folder: Path, stem: str, value: Any) -> dict[str, Any]:
    data = _json_bytes(value)
    digest = sha(data)
    target = folder / f"{stem}-{digest}.json"
    saved, action = store(target, data, root)
    return {
        "path": str(saved.relative_to(root)),
        "bytes": len(data),
        "sha256": digest,
        "action": action,
    }


def _error_type(error: BaseException) -> str:
    name = type(error).__name__.lower()
    message = str(error)
    if "auth" in name or re.search(r"\b(?:API )?Error (?:401|403)\b", message):
        return "auth_expired_or_rejected_stop_without_reauth"
    if "toomanyrequests" in name or re.search(r"\b(?:API )?Error 429\b", message):
        return "rate_limited_stop_without_retry"
    if "connection" in name or "timeout" in name:
        return "connection_error_stop_without_retry"
    return "api_call_failed"


def _endpoint_result(
    client: Any, dataset: str, method_name: str, expected_fields: tuple[str, ...],
    day: str, root: Path,
) -> tuple[dict[str, Any], bool]:
    value = getattr(client, method_name)(day)
    if value is None or value == {} or value == []:
        return {"status": "no_data_returned", "missing_or_null_fields": list(expected_fields)}, False
    _safe_tree(value)
    result: dict[str, Any] = {"status": "saved"}
    if isinstance(value, dict):
        result["missing_or_null_fields"] = [
            key for key in expected_fields if value.get(key) is None
        ]
    else:
        result["missing_or_null_fields"] = []
    result.update(_write_json(root, root / DATA_DIRNAME / day, dataset, value))
    return result, True


def archive_daily_health(
    client: Any,
    start_date: str,
    end_date: str,
    *,
    root: Path | None = None,
    today: date | None = None,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Fetch registered daily health endpoints once and save immutable JSON."""
    root = (root or GARMIN_ROOT).resolve()
    start, end = _parse_day(start_date), _parse_day(end_date)
    current_day = today or datetime.now(TZ).date()
    captured = captured_at or datetime.now(TZ)
    if end < start:
        return {"status": "error", "error_type": "end_before_start"}
    count = (end - start).days + 1
    if count > MAX_DAYS:
        return {"status": "error", "error_type": "range_exceeds_31_days", "days_requested": count}
    if end > current_day:
        return {"status": "error", "error_type": "future_date_not_allowed"}

    dates = [(start + timedelta(days=i)).isoformat() for i in range(count)]
    day_results: list[dict[str, Any]] = []
    query_count = 0
    stop_error: str | None = None

    for day in dates:
        entry: dict[str, Any] = {
            "date": day,
            "is_current_day_partial": day == current_day.isoformat(),
            "data_kind": "Garmin_API_JSON_not_FIT_or_ZIP",
            "endpoints": {},
            "not_attempted_after_error": [],
        }
        day_results.append(entry)
        for index, (dataset, method_name, expected) in enumerate(DAILY_ENDPOINTS):
            query_count += 1
            try:
                result, _ = _endpoint_result(
                    client, dataset, method_name, expected, day, root
                )
                entry["endpoints"][dataset] = result
            except Exception as exc:
                stop_error = (
                    "credential_field_detected" if isinstance(exc, CredentialFieldDetected)
                    else _error_type(exc)
                )
                entry["endpoints"][dataset] = {"status": "error", "error_type": stop_error}
                entry["not_attempted_after_error"] = [
                    item[0] for item in DAILY_ENDPOINTS[index + 1:]
                ]
                break
        if stop_error:
            break

    battery_result: dict[str, Any] = {"status": "not_attempted_after_error"} if stop_error else {}
    if not stop_error:
        query_count += 1
        try:
            battery = client.get_body_battery(start_date, end_date)
            if battery is None or battery == [] or battery == {}:
                battery_result = {
                    "status": "no_data_returned",
                    "missing_or_null_fields": list(BODY_BATTERY_FIELDS),
                }
            else:
                _safe_tree(battery)
                battery_result = {
                    "status": "saved",
                    "missing_or_null_fields": [],
                    **_write_json(
                        root, root / DATA_DIRNAME / "范围",
                        f"body_battery-{start_date}-to-{end_date}", battery,
                    ),
                }
                battery_dates = {
                    item.get("date") for item in battery
                    if isinstance(item, dict) and isinstance(item.get("date"), str)
                } if isinstance(battery, list) else set()
                battery_result["dates_with_returned_records"] = len(
                    battery_dates.intersection(dates)
                )
        except Exception as exc:
            stop_error = (
                "credential_field_detected" if isinstance(exc, CredentialFieldDetected)
                else _error_type(exc)
            )
            battery_result = {"status": "error", "error_type": stop_error}

    index_refs: list[dict[str, str]] = []
    for entry in day_results:
        entry["shared_ranges"] = {"body_battery": battery_result}
        entry["captured_at_local"] = captured.astimezone(TZ).isoformat(timespec="seconds")
        entry["source"] = "formal project Garmin China MCP registered read endpoints"
        entry["raw_object_note"] = (
            "Parsed API response objects are saved without field curation; "
            "they are not byte-for-byte HTTP captures and do not replace daily FIT/ZIP."
        )
        index = _write_json(
            root, root / DATA_DIRNAME / entry["date"], "index", entry
        )
        index_refs.append({"date": entry["date"], **index})

    attempted_dates = {entry["date"] for entry in day_results}
    manifest = {
        "schema_version": 1,
        "kind": "garmin_daily_health_api_archive_batch",
        "status": "error" if stop_error else "ok",
        "error_type": stop_error,
        "start_date": start_date,
        "end_date": end_date,
        "captured_at_local": captured.astimezone(TZ).isoformat(timespec="seconds"),
        "timezone": "UTC+08:00",
        "is_current_day_partial": current_day.isoformat() in dates,
        "days_requested": count,
        "days_attempted": len(day_results),
        "dates_not_attempted": [day for day in dates if day not in attempted_dates],
        "api_call_count": query_count,
        "daily_endpoints": [item[0] for item in DAILY_ENDPOINTS],
        "shared_range_endpoint": "body_battery",
        "body_battery_range": battery_result,
        "date_indexes": index_refs,
        "scope_note": (
            "Date-scoped API JSON only. Not a daily health FIT/ZIP export. "
            "Unregistered all-day heart-rate, stress and respiration series are not queried."
        ),
    }
    batch = _write_json(
        root, root / DATA_DIRNAME / "批次",
        f"batch-{start_date}-to-{end_date}", manifest,
    )
    manifest["batch_index"] = batch
    manifest["saved_json_objects"] = sum(
        1 for entry in day_results for result in entry["endpoints"].values()
        if result.get("status") == "saved"
    ) + int(battery_result.get("status") == "saved")
    manifest["missing_endpoint_count"] = sum(
        1 for entry in day_results for result in entry["endpoints"].values()
        if result.get("status") == "no_data_returned"
    ) + int(battery_result.get("status") == "no_data_returned")
    # The batch file is an immutable index; include its own path/hash in the return.
    return manifest

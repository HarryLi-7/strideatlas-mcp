"""Safe running-shoe management for the project MCP server.

All remote writes go through the shared ``write_guard.guarded`` contract.
Only explicit local confirmations contribute real mileage; Garmin defaults and
gear associations are never treated as proof of actual wear.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from .write_guard import guarded


from .paths import account_root
BASE = account_root()
GARMIN_ROOT = BASE / 'garmin connect'
PROJECT_ROOT = BASE
TZ = timezone(timedelta(hours=8))

DEFAULT_STATE_DIRNAME = "MCP跑鞋工作流"
LEDGER_FILENAME = "ledger.json"
GEAR_V2_LIST_PATH = "/gear-service/gear/v2/list"
INCREMENTAL_MANIFEST_REL = Path("增量同步") / "增量清单.json"
INCREMENTAL_MANIFEST_KIND = "garmin_incremental_sync_manifest"
INCREMENTAL_MANIFEST_SCHEMA = 1
TRAINING_TYPES = ("easy", "interval", "race", "long")
TRAINING_TYPE_SET = frozenset(TRAINING_TYPES)

# Garmin activityTypePk -> typeKey, as returned by get_activity_types.
ACTIVITY_TYPE_MAPPING = {
    1: "running",
    2: "cycling",
    3: "hiking",
    4: "other",
    5: "mountain_biking",
    6: "trail_running",
    7: "street_running",
    8: "track_running",
    9: "walking",
    10: "road_biking",
    13: "strength_training",
    15: "casual_walking",
    16: "speed_walking",
    18: "treadmill_running",
    19: "cyclocross",
    20: "downhill_biking",
    21: "track_cycling",
    22: "recumbent_cycling",
    25: "indoor_cycling",
    26: "swimming",
    27: "lap_swimming",
    28: "open_water_swimming",
    143: "gravel_cycling",
    152: "virtual_ride",
    153: "virtual_run",
    154: "obstacle_run",
    156: "indoor_running",
    175: "e_bike_mountain",
    176: "e_bike_fitness",
    181: "ultra_run",
}
RUNNING_ACTIVITY_TYPES = tuple(
    ACTIVITY_TYPE_MAPPING[pk]
    for pk in (1, 6, 7, 8, 18, 153, 154, 156, 181)
)
RUNNING_ACTIVITY_TYPE_SET = frozenset(RUNNING_ACTIVITY_TYPES)
SHOE_TYPE_NAMES = frozenset({"shoes", "shoe"})
NOTE_TYPES = frozenset({"wear", "symptom", "general"})
REVOKED_MANIFEST_STATUSES = frozenset({"revoked", "revocation", "inactive", "unconfirmed"})


class ShoesError(ValueError):
    """Expected validation or domain error with a stable code."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _rejected(code: str, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "rejected", "error_type": code}
    if extra:
        result.update(extra)
    return result


def _json_safe(value: Any) -> Any:
    """Deep-copy into JSON-compatible scalars; reject NaN/inf later at dumps."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return repr(value)


def _now() -> datetime:
    return datetime.now(TZ)


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _error_category(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    message = str(exc)
    if "auth" in name or re.search(r"(?:API\s*)?Error\s*(?:401|403)\b", message):
        return "auth_expired_or_rejected"
    if "toomanyrequests" in name or re.search(r"(?:API\s*)?Error\s*429\b", message):
        return "rate_limited"
    if "timeout" in name or "timed out" in message.lower():
        return "timeout"
    if "connection" in name:
        return "connection_error"
    if "404" in message or "notfound" in name:
        return "not_found_or_unavailable"
    return "api_call_failed"


# ---------------------------------------------------------------------------
# Validation and normalization helpers


def _check_dry_run(value: Any) -> bool:
    if type(value) is not bool:
        raise ShoesError("dry_run_must_be_boolean")
    return value


def _require_activity_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ShoesError("activity_id_must_be_positive_integer")
    return value


def _positive_int(value: Any, code: str, minimum: int = 1, maximum: int = 1000000) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ShoesError(code)
    return value


def _positive_float(value: Any, code: str, maximum: float = 1e8) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ShoesError(code)
    number = float(value)
    if not math.isfinite(number) or number <= 0 or number > maximum:
        raise ShoesError(code)
    return number


def _opt_positive_float(value: Any, code: str, maximum: float = 1e8) -> float | None:
    if value is None:
        return None
    return _positive_float(value, code, maximum)


def _clean_text(value: Any, code: str, *, required: bool = False, max_len: int = 2000) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ShoesError(code)
    cleaned = value.strip()
    if required and not cleaned:
        raise ShoesError(code)
    if len(cleaned) > max_len:
        raise ShoesError(code)
    return cleaned


def _parse_iso_date(value: Any, code: str) -> str:
    if not isinstance(value, str):
        raise ShoesError(code)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ShoesError(code) from exc
    if parsed.isoformat() != value:
        raise ShoesError(code)
    return value


def _date_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    candidate = text[:10]
    try:
        parsed = date.fromisoformat(candidate)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.isoformat() == candidate else None


def _normalize_uuid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    if not raw:
        return None
    pattern = (
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        r"|[0-9a-f]{32}"
    )
    if not re.fullmatch(pattern, raw):
        return None
    return raw.replace("-", "")


def _input_uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise ShoesError("invalid_gear_uuid")
    normalized = _normalize_uuid(value)
    if not normalized:
        raise ShoesError("invalid_gear_uuid")
    return normalized


def _type_is_shoe(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = re.sub(r"[\s\-]+", "_", value.strip().lower())
    return normalized in SHOE_TYPE_NAMES


def _km_from_m(distance_m: float) -> float:
    return round(float(distance_m) / 1000.0, 5)


def _compact_label(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", value.lower())


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _int_or_none(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _normalize_symptoms(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts: list[Any] = re.split(r"[\n;；]+", value)
    elif isinstance(value, list):
        parts = value
    else:
        raise ShoesError("invalid_symptoms")
    output: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise ShoesError("invalid_symptoms")
        text = part.strip()
        if not text:
            continue
        if len(text) > 500:
            raise ShoesError("symptom_text_too_long")
        output.append(text)
    if len(output) > 30:
        raise ShoesError("too_many_symptoms")
    return output


def _normalize_note_type(value: Any) -> str:
    if value is None or value == "":
        return "general"
    if not isinstance(value, str):
        raise ShoesError("invalid_note_type")
    normalized = value.strip().lower()
    if normalized not in NOTE_TYPES:
        raise ShoesError("invalid_note_type")
    return normalized


def _normalize_running_types(activity_type: Any, activity_types: Any) -> list[str]:
    if activity_types is None:
        raw: list[Any] = [activity_type if activity_type not in (None, "") else "running"]
    else:
        if not isinstance(activity_types, list) or not activity_types:
            raise ShoesError("activity_types_must_be_non_empty_list")
        if len(activity_types) > 12:
            raise ShoesError("too_many_activity_types")
        raw = activity_types
    output: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ShoesError("invalid_activity_type")
        key = item.strip().lower().replace("-", "_")
        if key not in RUNNING_ACTIVITY_TYPE_SET:
            raise ShoesError("unsupported_running_activity_type")
        if key not in output:
            output.append(key)
    return output


# ---------------------------------------------------------------------------
# Garmin read helpers


def _profile_id(client: Any) -> Any:
    device = client.get_device_last_used()
    candidates: list[Any] = []
    if isinstance(device, dict):
        candidates.extend(
            device.get(key)
            for key in ("userProfileNumber", "userProfilePk", "userProfileId", "profileId")
        )
    pid = next((item for item in candidates if item not in (None, "")), None)
    if pid is None:
        profile = client.get_user_profile()
        if isinstance(profile, dict):
            for key in ("userProfileNumber", "userProfilePk", "userProfileId", "profileId"):
                if profile.get(key) not in (None, ""):
                    pid = profile[key]
                    break
    if pid is None or (isinstance(pid, str) and not pid.strip()):
        raise ShoesError("profile_id_unavailable")
    return pid


def _raw_list(value: Any, keys: tuple[str, ...] = ()) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in keys:
            nested = value.get(key)
            if isinstance(nested, list):
                return nested
        return [value]
    return []


def _parse_defaults(raw: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    if raw is None:
        entries: list[Any] = []
    elif isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = None  # type: ignore[assignment]
        for key in ("defaults", "gearDefaults", "gear_defaults", "activityTypes"):
            if isinstance(raw.get(key), list):
                entries = raw[key]
                break
        if entries is None:
            entries = [raw] if any(k in raw for k in ("uuid", "gearUUID", "gearUuid")) else []
    else:
        entries = []
    by_activity: dict[str, list[str]] = {}
    by_uuid: dict[str, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("defaultGear") is False:
            continue
        uuid = _normalize_uuid(
            entry.get("uuid") or entry.get("gearUUID") or entry.get("gearUuid")
            or entry.get("gear_uuid")
        )
        if not uuid:
            continue
        activity_key: Any = None
        for key_name in ("activityTypeKey", "typeKey", "activityType"):
            raw_key = entry.get(key_name)
            if isinstance(raw_key, str) and raw_key.strip():
                activity_key = raw_key.strip()
                break
        if not activity_key:
            pk = entry.get("activityTypePk")
            if pk is None:
                pk = entry.get("activityTypeId")
            if isinstance(pk, str) and pk.strip().isdigit():
                pk = int(pk.strip())
            if isinstance(pk, int) and not isinstance(pk, bool):
                activity_key = ACTIVITY_TYPE_MAPPING.get(pk, f"activity_{pk}")
        if not isinstance(activity_key, str) or not activity_key.strip():
            continue
        key = activity_key.strip().lower()
        if uuid not in by_activity.setdefault(key, []):
            by_activity[key].append(uuid)
        if key not in by_uuid.setdefault(uuid, []):
            by_uuid[uuid].append(key)
    return by_activity, by_uuid


def _fetch_v2_notes(client: Any) -> tuple[dict[str, Any], str | None]:
    connectapi = getattr(client, "connectapi", None)
    if not callable(connectapi):
        return {}, None
    try:
        raw = connectapi(GEAR_V2_LIST_PATH)
    except Exception as exc:  # optional endpoint; never fail the main read
        return {}, _error_category(exc)
    if not isinstance(raw, list):
        return {}, "v2_notes_unexpected_response"
    notes: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        uuid = _normalize_uuid(item.get("uuid"))
        if uuid and "notes" in item:
            notes[uuid] = item.get("notes")
    return notes, None


def _normalize_gear_item(
    raw: dict[str, Any],
    *,
    stats: dict[str, Any] | None = None,
    stats_error: str | None = None,
    notes_override: Any = ...,
    has_notes_override: bool = False,
) -> dict[str, Any] | None:
    uuid = _normalize_uuid(raw.get("uuid") or raw.get("gearUUID") or raw.get("gearUuid"))
    if not uuid:
        return None
    gear_type = None
    for key in ("gearTypeName", "gearType", "type"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            gear_type = value.strip()
            break
    name = raw.get("displayName")
    if name is not None and not isinstance(name, str):
        name = None
    if isinstance(name, str):
        name = name.strip() or None
    full_name = raw.get("customMakeModel")
    if full_name is not None and not isinstance(full_name, str):
        full_name = None
    if isinstance(full_name, str):
        full_name = full_name.strip() or None
    status_raw = raw.get("gearStatusName") or raw.get("status")
    status = status_raw.strip().lower() if isinstance(status_raw, str) and status_raw.strip() else None
    maximum = _number_or_none(raw.get("maximumMeters"))
    max_km = round(maximum / 1000.0, 3) if maximum is not None and maximum > 0 else None
    notes = None
    if has_notes_override:
        notes = notes_override
    elif "notes" in raw:
        notes = raw.get("notes")
    item: dict[str, Any] = {
        "uuid": uuid,
        "gear_pk": _int_or_none(raw.get("gearPk")),
        "name": name,
        "full_name": full_name,
        "label": name or full_name or uuid,
        "type": gear_type,
        "is_shoe": _type_is_shoe(gear_type),
        "status": status,
        "date_begin": _date_or_none(raw.get("dateBegin")),
        "date_end": _date_or_none(raw.get("dateEnd")),
        "max_distance_km": max_km,
        "notes": notes,
        "garmin_associated_activity_count": None,
        "garmin_associated_distance_km": None,
    }
    if stats is not None:
        if isinstance(stats, dict) and stats:
            total_distance = _number_or_none(stats.get("totalDistance"))
            total_activities = stats.get("totalActivities")
            if isinstance(total_activities, int) and not isinstance(total_activities, bool):
                item["garmin_associated_activity_count"] = total_activities
            elif isinstance(total_activities, float) and total_activities.is_integer():
                item["garmin_associated_activity_count"] = int(total_activities)
            if total_distance is not None and total_distance >= 0:
                item["garmin_associated_distance_km"] = round(total_distance / 1000.0, 3)
        elif isinstance(stats, dict) and not stats:
            item["stats_status"] = "empty_response"
    if stats_error is not None:
        item["stats_error"] = stats_error
    return item


def _fetch_catalog(
    client: Any,
    *,
    include_stats: bool = False,
    include_notes: bool = True,
) -> dict[str, Any]:
    pid = _profile_id(client)
    raw_gear = client.get_gear(pid)
    if isinstance(raw_gear, dict):
        items = None
        for key in ("gear", "gearList", "gears"):
            if isinstance(raw_gear.get(key), list):
                items = raw_gear[key]
                break
        if items is None:
            items = [raw_gear] if any(k in raw_gear for k in ("uuid", "gearUUID")) else []
    elif isinstance(raw_gear, list):
        items = raw_gear
    else:
        items = []
    defaults_raw = client.get_gear_defaults(pid)
    defaults_by_activity, defaults_by_uuid = _parse_defaults(defaults_raw)
    notes_by_uuid: dict[str, Any] = {}
    notes_error: str | None = None
    if include_notes:
        notes_by_uuid, notes_error = _fetch_v2_notes(client)
    gear: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        uuid = _normalize_uuid(raw.get("uuid") or raw.get("gearUUID"))
        if not uuid:
            continue
        stats: dict[str, Any] | None = None
        stats_error: str | None = None
        if include_stats:
            try:
                fetched = client.get_gear_stats(uuid)
                stats = fetched if isinstance(fetched, dict) else {}
            except Exception as exc:
                stats_error = _error_category(exc)
        item = _normalize_gear_item(
            raw,
            stats=stats,
            stats_error=stats_error,
            notes_override=notes_by_uuid.get(uuid),
            has_notes_override=uuid in notes_by_uuid,
        )
        if item:
            item["is_default_for"] = list(defaults_by_uuid.get(uuid, []))
            gear.append(item)
    return {
        "profile_id": pid,
        "gear": gear,
        "by_uuid": {item["uuid"]: item for item in gear},
        "shoes": [item for item in gear if item["is_shoe"]],
        "defaults_by_activity": defaults_by_activity,
        "defaults_by_uuid": defaults_by_uuid,
        "v2_notes_available": bool(notes_by_uuid),
        "v2_notes_error": notes_error,
    }


def _public_gear(item: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "uuid", "name", "full_name", "label", "type", "is_shoe", "status",
        "date_begin", "date_end", "max_distance_km", "notes", "is_default_for",
        "garmin_associated_activity_count", "garmin_associated_distance_km",
        "stats_error", "stats_status",
    )
    return {key: item.get(key) for key in keys if key in item}


def _resolve_shoe(
    catalog: dict[str, Any],
    gear_uuid: Any,
    gear_name: Any,
    *,
    require_active: bool,
) -> dict[str, Any]:
    uuid_input = _clean_text(gear_uuid, "invalid_gear_uuid", max_len=64)
    name_input = _clean_text(gear_name, "invalid_gear_name", max_len=200)
    if not uuid_input and not name_input:
        raise ShoesError("shoe_identifier_required")
    target: dict[str, Any] | None = None
    if uuid_input:
        normalized = _input_uuid(uuid_input)
        target = catalog["by_uuid"].get(normalized)
        if not target:
            raise ShoesError("shoe_not_found")
        if not target["is_shoe"]:
            raise ShoesError("not_a_shoe_gear", "target gear is not type Shoes")
    if name_input:
        folded = " ".join(name_input.casefold().split())
        exact_matches = [
            item for item in catalog["shoes"]
            if any(
                isinstance(label, str) and " ".join(label.casefold().split()) == folded
                for label in (item.get("name"), item.get("full_name"))
            )
        ]
        matches = exact_matches
        if not matches:
            # Match punctuation/space variants such as "Bondi 9" -> "Bondi9".
            compact_input = _compact_label(name_input)
            if compact_input:
                matches = [
                    item for item in catalog["shoes"]
                    if any(
                        isinstance(label, str) and _compact_label(label) == compact_input
                        for label in (item.get("name"), item.get("full_name"))
                    )
                ]
        if not matches:
            raise ShoesError("shoe_not_found")
        unique = {item["uuid"]: item for item in matches}
        if len(unique) > 1:
            raise ShoesError(
                "ambiguous_shoe_name",
                "multiple shoes match that name",
            )
        named = next(iter(unique.values()))
        if target and target["uuid"] != named["uuid"]:
            raise ShoesError("gear_identity_mismatch")
        target = named
    assert target is not None
    if require_active and target.get("status") not in (None, "active"):
        raise ShoesError("shoe_not_active")
    return target


def _public_shoe(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "uuid": item["uuid"],
        "name": item.get("name"),
        "full_name": item.get("full_name"),
        "label": item.get("label"),
        "type": item.get("type"),
        "is_shoe": item.get("is_shoe"),
        "status": item.get("status"),
        "max_distance_km": item.get("max_distance_km"),
    }


def _raw_gear_links(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("gear", "gearList", "items", "results"):
            if isinstance(value.get(key), list):
                return [item for item in value[key] if isinstance(item, dict)]
        if any(key in value for key in ("uuid", "gearUUID", "gearTypeName", "displayName")):
            return [value]
    return []


def _classify_activity_gear(
    raw_items: list[dict[str, Any]],
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in raw_items:
        uuid = _normalize_uuid(item.get("uuid") or item.get("gearUUID") or item.get("gearUuid"))
        catalog_item = catalog["by_uuid"].get(uuid) if uuid else None
        raw_type = None
        for key in ("gearTypeName", "gearType", "type"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                raw_type = value.strip()
                break
        catalog_type = catalog_item.get("type") if catalog_item else None
        gear_type = raw_type or catalog_type
        if catalog_item is not None:
            is_shoe = bool(catalog_item["is_shoe"]) and (raw_type is None or _type_is_shoe(raw_type))
        else:
            is_shoe = bool(raw_type and _type_is_shoe(raw_type))
        name = item.get("displayName") or item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = (catalog_item or {}).get("name")
        full_name = item.get("customMakeModel") or item.get("full_name")
        if not isinstance(full_name, str) or not full_name.strip():
            full_name = (catalog_item or {}).get("full_name")
        name = name.strip() if isinstance(name, str) and name.strip() else None
        full_name = full_name.strip() if isinstance(full_name, str) and full_name.strip() else None
        if is_shoe:
            classification = "shoe"
        elif gear_type is None and uuid is None:
            classification = "unclassified"
        elif gear_type is None:
            classification = "unclassified"
        else:
            classification = "non_shoe"
        result.append({
            "uuid": uuid,
            "original_uuid": item.get("uuid") or item.get("gearUUID"),
            "gear_pk": _int_or_none(item.get("gearPk")),
            "name": name,
            "full_name": full_name,
            "label": name or full_name or uuid or "unclassified_gear",
            "type": gear_type,
            "is_shoe": is_shoe,
            "classification": classification,
        })
    return result


def _fetch_activity_gear(
    client: Any,
    activity_id: int,
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    raw = client.get_activity_gear(activity_id)
    return _classify_activity_gear(_raw_gear_links(raw), catalog)


def _public_gear_link(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "uuid": item.get("uuid"),
        "name": item.get("name"),
        "full_name": item.get("full_name"),
        "label": item.get("label"),
        "type": item.get("type"),
        "is_shoe": item.get("is_shoe"),
        "classification": item.get("classification"),
    }


def _activity_type_key(raw: dict[str, Any]) -> str | None:
    value = raw.get("activityType")
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    if isinstance(value, dict):
        key = value.get("typeKey")
        if isinstance(key, str) and key.strip():
            return key.strip().lower()
        type_id = value.get("typeId")
        if isinstance(type_id, int) and not isinstance(type_id, bool):
            return ACTIVITY_TYPE_MAPPING.get(type_id, f"activity_{type_id}")
    dto = raw.get("activityTypeDTO")
    if isinstance(dto, dict):
        key = dto.get("typeKey")
        if isinstance(key, str) and key.strip():
            return key.strip().lower()
        type_id = dto.get("typeId")
        if isinstance(type_id, int) and not isinstance(type_id, bool):
            return ACTIVITY_TYPE_MAPPING.get(type_id, f"activity_{type_id}")
    key_val = raw.get("activityTypeKey") or raw.get("type")
    if isinstance(key_val, str) and key_val.strip():
        return key_val.strip().lower()
    return None


def _normalize_activity(raw: Any, fallback_id: int | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    summary = raw.get("summaryDTO") if isinstance(raw.get("summaryDTO"), dict) else {}
    activity_id = _int_or_none(raw.get("activityId") or raw.get("id"))
    if activity_id is None:
        activity_id = fallback_id
    name = raw.get("activityName") or raw.get("name") or raw.get("activity_name")
    if not isinstance(name, str):
        name = None
    start_local = (
        raw.get("startTimeLocal") or raw.get("start_time_local") or raw.get("startTime")
        or raw.get("start_time") or summary.get("startTimeLocal") or summary.get("startTime")
    )
    if not isinstance(start_local, str):
        start_local = None
    distance_m = None
    for value in (
        summary.get("distance"), raw.get("distance"), raw.get("distance_meters"),
        raw.get("distance_m"),
    ):
        number = _number_or_none(value)
        if number is not None:
            distance_m = number
            break
    duration_s = None
    for value in (summary.get("duration"), raw.get("duration"), raw.get("duration_seconds")):
        number = _number_or_none(value)
        if number is not None:
            duration_s = number
            break
    event_type = raw.get("eventType") or raw.get("event_type")
    if isinstance(event_type, dict):
        event_type = event_type.get("typeKey")
    if not isinstance(event_type, str):
        event_type = None
    return {
        "activity_id": activity_id,
        "name": name,
        "date": _date_or_none(start_local),
        "start_time_local": start_local,
        "distance_m": distance_m,
        "distance_km": _km_from_m(distance_m) if distance_m is not None else None,
        "duration_s": duration_s,
        "activity_type": _activity_type_key(raw),
        "event_type": event_type,
    }


def _fetch_activity(client: Any, activity_id: int) -> dict[str, Any]:
    raw = client.get_activity(activity_id)
    if not isinstance(raw, dict):
        raise ShoesError("activity_not_found_or_invalid")
    return _normalize_activity(raw, fallback_id=activity_id)


def _fetch_defaults_only(client: Any, profile_id: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    raw = client.get_gear_defaults(profile_id)
    return _parse_defaults(raw)


def _default_uuids_for_activity(catalog: dict[str, Any], activity_type: str | None) -> list[str]:
    if not activity_type:
        return []
    return list(catalog["defaults_by_activity"].get(activity_type, []))


def _is_default_association(catalog: dict[str, Any], activity_type: str | None, gear_uuid: str) -> bool:
    if not activity_type:
        return False
    return gear_uuid in catalog["defaults_by_activity"].get(activity_type, [])


# ---------------------------------------------------------------------------
# Local confirmed ledger and archived structured evidence


def _state_dir() -> Path:
    return GARMIN_ROOT / DEFAULT_STATE_DIRNAME


def _ledger_path() -> Path:
    return _state_dir() / LEDGER_FILENAME


def _empty_state() -> dict[str, Any]:
    return {"schema_version": 1, "next_event_id": 1, "events": [], "updated_at": None}


def _load_state(path: Path | None = None) -> dict[str, Any]:
    target = path or _ledger_path()
    if not target.exists():
        return _empty_state()
    if target.is_symlink() or not target.is_file():
        raise ShoesError("invalid_local_ledger")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ShoesError("invalid_local_ledger") from exc
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ShoesError("invalid_local_ledger")
    events = [event for event in data["events"] if isinstance(event, dict)]
    next_id = data.get("next_event_id")
    if type(next_id) is not int or next_id < 1:
        next_id = len(events) + 1
    state: dict[str, Any] = {
        "schema_version": 1,
        "next_event_id": next_id,
        "events": events,
        "updated_at": data.get("updated_at"),
    }
    return state


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(payload, encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _local_activity_states(state: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Latest local confirmation or revocation per activity ID (order wins)."""
    states: dict[int, dict[str, Any]] = {}
    for event in state.get("events", []):
        if not isinstance(event, dict):
            continue
        kind = event.get("kind")
        activity_id = event.get("activity_id")
        if kind in ("confirmation", "revocation") and type(activity_id) is int:
            states[activity_id] = event
    return states


def _active_confirmations(state: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {
        aid: event for aid, event in _local_activity_states(state).items()
        if event.get("kind") == "confirmation"
    }


def _latest_preferences(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Latest explicit preference event per training type."""
    prefs: dict[str, dict[str, Any]] = {}
    for event in state.get("events", []):
        if not isinstance(event, dict) or event.get("kind") != "preference":
            continue
        training_type = event.get("training_type")
        if isinstance(training_type, str) and training_type in TRAINING_TYPE_SET:
            prefs[training_type] = event
    return prefs


def _latest_shoe_usage_tags(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Latest explicit usage-tag event per shoe UUID."""
    result: dict[str, dict[str, Any]] = {}
    for event in state.get("events", []):
        if not isinstance(event, dict) or event.get("kind") != "usage_tags":
            continue
        shoe_uuid = event.get("shoe_uuid")
        if isinstance(shoe_uuid, str) and shoe_uuid:
            result[shoe_uuid] = event
    return result


def _note_events(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(event, event_id=event.get("event_id"))
        for event in state.get("events", [])
        if isinstance(event, dict) and event.get("kind") == "note"
    ]


def _sorted_confirmations(confirmations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        confirmations,
        key=lambda item: (str(item.get("activity_date") or ""), int(item.get("activity_id") or 0)),
        reverse=True,
    )


def _archive_root() -> Path:
    return PROJECT_ROOT


def _read_json_if_small(path: Path, *, max_bytes: int = 5_000_000) -> Any:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _archive_activity_date_from_laps(data: dict[str, Any]) -> str | None:
    laps = data.get("laps")
    if isinstance(laps, list):
        for lap in laps:
            if not isinstance(lap, dict):
                continue
            raw = lap.get("start_utc") or lap.get("start_local")
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(TZ)
                return parsed.date().isoformat()
            except ValueError:
                continue
    return None


def _load_archived_evidence(archive_root: Path | None = None) -> list[dict[str, Any]]:
    """Read bounded, explicit structured evidence without trusting prose."""
    root = archive_root or _archive_root()
    if not root.exists() or not root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    seen_activity_ids: set[int] = set()

    evidence_dir = root / "装备凭据"
    if evidence_dir.is_dir():
        for path in sorted(evidence_dir.glob("*/首次试跑反馈.json"))[:50]:
            data = _read_json_if_small(path)
            if not isinstance(data, dict) or data.get("record_type") != "first_confirmed_run_feedback":
                continue
            activity = data.get("activity") if isinstance(data.get("activity"), dict) else {}
            shoe = data.get("shoe") if isinstance(data.get("shoe"), dict) else {}
            attribution = (
                activity.get("gear_attribution")
                if isinstance(activity.get("gear_attribution"), dict) else {}
            )
            aid = _int_or_none(activity.get("garmin_activity_id") or data.get("activity_id"))
            brand = _clean_text(shoe.get("brand"), "archive", max_len=100) if isinstance(shoe.get("brand"), str) else ""
            model = _clean_text(shoe.get("model"), "archive", max_len=100) if isinstance(shoe.get("model"), str) else ""
            label = " ".join(part for part in (brand, model) if part).strip()
            if not label:
                raw_label = attribution.get("user_confirmed_actual_shoe")
                label = raw_label.strip() if isinstance(raw_label, str) else ""
            confirmed_text = attribution.get("user_confirmed_actual_shoe")
            explicit = (
                isinstance(confirmed_text, str) and bool(confirmed_text.strip())
            ) or (isinstance(shoe.get("actual_use_source"), str) and "用户明确确认" in shoe["actual_use_source"])
            measurements = (
                activity.get("fit_measurements_as_reported")
                if isinstance(activity.get("fit_measurements_as_reported"), dict) else {}
            )
            distance = _number_or_none(measurements.get("distance_m"))
            activity_date = _date_or_none(activity.get("activity_date") or data.get("record_date"))
            if not (aid and aid > 0 and explicit and label and distance is not None and distance > 0):
                continue
            if aid in seen_activity_ids:
                continue
            symptoms: list[str] = []
            observations = data.get("subjective_observations")
            if isinstance(observations, dict):
                slow = observations.get("slow_running")
                if isinstance(slow, str) and slow.strip():
                    symptoms.append(slow.strip()[:500])
            try:
                relative = str(path.relative_to(root))
            except ValueError:
                relative = path.name
            found.append({
                "source_type": "archived_structured_evidence",
                "evidence_ref": relative,
                "activity_id": aid,
                "activity_date": activity_date,
                "shoe_label": label,
                "distance_m": distance,
                "distance_km": _km_from_m(distance),
                "symptoms": symptoms,
                "wear_notes": "",
                "user_confirmation_excerpt": (
                    confirmed_text.strip() if isinstance(confirmed_text, str) else ""
                )[:300],
                "counted_in_local_ledger": False,
            })
            seen_activity_ids.add(aid)

    garmin_root = root / "garmin connect"
    sync_dir = garmin_root / "增量同步"
    if sync_dir.is_dir():
        paths = sorted(sync_dir.glob("*/*/训练分析数据.json"))[:200]
        for path in paths:
            data = _read_json_if_small(path)
            if not isinstance(data, dict):
                continue
            feedback = data.get("user_feedback")
            if not isinstance(feedback, dict):
                continue
            actual = feedback.get("actual_shoes")
            if (
                not isinstance(actual, str)
                or "本人确认" not in actual
                or "未确认" in actual
                or "未获" in actual
            ):
                continue
            aid = _int_or_none(data.get("activity_id"))
            distance = _number_or_none(data.get("fit_distance_m"))
            label = re.split(r"[（(]", actual, maxsplit=1)[0].strip()
            if not (aid and aid > 0 and label and distance is not None and distance > 0):
                continue
            if aid in seen_activity_ids:
                continue
            activity_date = _archive_activity_date_from_laps(data)
            if not activity_date:
                # Sync directory is named by local date.
                try:
                    candidate = path.parents[1].name
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
                        activity_date = _date_or_none(candidate)
                except IndexError:
                    pass
            wear_notes = ""
            verbatim = feedback.get("verbatim")
            if isinstance(verbatim, str) and "没有任何不适" in verbatim:
                wear_notes = verbatim.strip()[:500]
            try:
                relative = str(path.relative_to(root))
            except ValueError:
                relative = path.name
            found.append({
                "source_type": "archived_structured_evidence",
                "evidence_ref": relative,
                "activity_id": aid,
                "activity_date": activity_date,
                "shoe_label": label,
                "distance_m": distance,
                "distance_km": _km_from_m(distance),
                "symptoms": [],
                "wear_notes": wear_notes,
                "user_confirmation_excerpt": actual.strip()[:300],
                "counted_in_local_ledger": False,
            })
            seen_activity_ids.add(aid)

    return sorted(found, key=lambda item: (str(item.get("activity_date") or ""), item["activity_id"]))


def _canonical_aid(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) > 0:
            return int(text)
    return None


def _incremental_manifest_path() -> Path:
    return GARMIN_ROOT / INCREMENTAL_MANIFEST_REL


def _manifest_allowed_root(manifest_path: Path) -> Path:
    try:
        parent = manifest_path.resolve(strict=False).parent
    except Exception:
        parent = manifest_path.parent
    if parent.name == "增量同步":
        return parent.parent
    return parent


def _display_evidence_ref(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_ROOT.resolve()))
    except Exception:
        return str(path)


def _read_manifest_analysis(path_value: Any, manifest_path: Path) -> dict[str, Any] | None:
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    root = _manifest_allowed_root(manifest_path)
    try:
        root_resolved = root.resolve(strict=False)
        candidate = Path(path_value.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate.is_symlink() or not candidate.is_file():
            return None
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root_resolved):
            return None
        if resolved.stat().st_size > 5_000_000:
            return None
        data = json.loads(resolved.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _manifest_activity_meta(entry: Any, manifest_path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "activity_date": None,
        "activity_name": None,
        "activity_type": None,
        "distance_m": None,
        "metadata_source": None,
    }
    if not isinstance(entry, dict):
        return meta
    layers: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
    analysis = _read_manifest_analysis(entry.get("analysis_path"), manifest_path)
    if isinstance(analysis, dict):
        summary = analysis.get("summary") if isinstance(analysis.get("summary"), dict) else {}
        layers.append(("analysis_path", summary, analysis))
    derived = entry.get("derived") if isinstance(entry.get("derived"), dict) else None
    if derived is not None:
        summary = derived.get("summary") if isinstance(derived.get("summary"), dict) else derived
        layers.append(("derived", summary, None))
    if isinstance(entry.get("summary"), dict):
        layers.append(("manifest_summary", entry["summary"], None))
    layers.append(("manifest_entry", entry, None))
    if isinstance(entry.get("list_record"), dict):
        layers.append(("list_record", entry["list_record"], None))

    def first_text(*values: Any) -> str | None:
        for value in values:
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    for source_name, data, top in layers:
        if meta["activity_name"] is None:
            name = first_text(
                (top or {}).get("activity_name") if top else None,
                data.get("activity_name"), data.get("activityName"), data.get("name"),
            )
            if name:
                meta["activity_name"] = name
        if meta["activity_type"] is None:
            raw_type = (
                data.get("activity_type") or data.get("activityType") or data.get("type")
            )
            if isinstance(raw_type, dict):
                raw_type = raw_type.get("typeKey") or raw_type.get("type_key")
            if isinstance(raw_type, str) and raw_type.strip():
                meta["activity_type"] = raw_type.strip().lower()
        if meta["activity_date"] is None:
            for obj in (top, data):
                if not isinstance(obj, dict):
                    continue
                for key in ("date_local", "activity_date", "date"):
                    day = _date_or_none(obj.get(key))
                    if day:
                        meta["activity_date"] = day
                        break
                if meta["activity_date"]:
                    break
                for key in (
                    "start_time_local", "startTimeLocal", "start_time", "startTime",
                ):
                    day = _date_or_none(obj.get(key))
                    if day:
                        meta["activity_date"] = day
                        break
                if meta["activity_date"]:
                    break
        if meta["distance_m"] is None:
            distance = None
            for key in ("distance_m", "distance_meters", "distance"):
                value = _number_or_none(data.get(key))
                if value is not None and value > 0:
                    distance = value
                    break
            if distance is not None:
                meta["distance_m"] = float(distance)
                meta["metadata_source"] = source_name
    return meta


def _manifest_history_event(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    raw_label = item.get("label")
    label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else None
    action = str(
        item.get("action") or item.get("kind") or item.get("event") or item.get("status") or ""
    ).strip().lower()
    revoked = (
        item.get("revoked") is True
        or item.get("active") is False
        or action in {"revoke", "revoked", "revocation", "unconfirm", "unconfirmed", "inactive", "deactivate", "deactivated"}
        or label is None
    )
    timestamp = ""
    for key in (
        "recorded_at_local", "recorded_at", "confirmed_at_local", "confirmed_at",
        "revoked_at_local", "revoked_at", "timestamp", "at",
    ):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            timestamp = value.strip()
            break
    return {
        "state": "revoked" if revoked else "confirmed",
        "label": None if revoked else label,
        "timestamp": timestamp,
        "source": item.get("source") if isinstance(item.get("source"), str) else None,
    }


def _parse_manifest_confirmation(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    status = str(entry.get("status") or "").strip().lower()
    confirmed_at = ""
    for key in ("confirmed_at_local", "confirmed_at", "recorded_at_local", "recorded_at"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            confirmed_at = value.strip()
            break
    revoked_at = ""
    for key in ("revoked_at_local", "revoked_at", "revoked_at_utc"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            revoked_at = value.strip()
            break
    raw_label = entry.get("label")
    label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else None
    hard_revoke = (
        entry.get("revoked") is True
        or entry.get("active") is False
        or status in REVOKED_MANIFEST_STATUSES
    )
    explicit_revoke = bool(
        hard_revoke
        or (
            revoked_at
            and not (label is not None and confirmed_at and confirmed_at > revoked_at)
        )
    )
    history = entry.get("history") if isinstance(entry.get("history"), list) else []
    history_events = [event for event in (_manifest_history_event(x) for x in history) if event]
    latest_history = history_events[-1] if history_events else None
    source = entry.get("source") if isinstance(entry.get("source"), str) and entry.get("source").strip() else "incremental_manifest"
    previous_label = label
    if previous_label is None:
        for event in reversed(history_events):
            if event["state"] == "confirmed" and event["label"]:
                previous_label = event["label"]
                break

    if "label" not in entry and not explicit_revoke and label is None:
        if latest_history and latest_history["state"] == "confirmed" and latest_history["label"]:
            label = latest_history["label"]
            confirmed_at = confirmed_at or latest_history["timestamp"]
        else:
            return None

    state = "revoked"
    active_label = None
    event_ts = revoked_at or confirmed_at
    if label is not None and not explicit_revoke:
        state = "confirmed"
        active_label = label
        event_ts = confirmed_at
        if latest_history and latest_history["state"] == "revoked":
            history_ts = latest_history["timestamp"]
            if not confirmed_at or not history_ts or history_ts >= confirmed_at:
                state = "revoked"
                active_label = None
                event_ts = history_ts or revoked_at or confirmed_at
    elif label is not None and explicit_revoke:
        # Explicit revocation wins; old label is retained only for diagnostics.
        state = "revoked"
        active_label = None
        event_ts = revoked_at or confirmed_at

    return {
        "state": state,
        "label": active_label,
        "previous_label": previous_label,
        "source": source,
        "confirmed_at": confirmed_at,
        "revoked_at": revoked_at if state == "revoked" else "",
        "event_ts": event_ts,
        "history_count": len(history_events),
        "ambiguous_duplicate": False,
    }


def _choose_manifest_duplicate(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    same = (
        existing.get("state") == incoming.get("state")
        and existing.get("label") == incoming.get("label")
    )
    if same:
        return incoming if incoming.get("_order", 0) >= existing.get("_order", 0) else existing
    old_ts = existing.get("event_ts") or ""
    new_ts = incoming.get("event_ts") or ""
    if old_ts and new_ts and old_ts != new_ts:
        return incoming if new_ts > old_ts else existing
    if old_ts and not new_ts:
        return existing
    if new_ts and not old_ts:
        return incoming
    # Equal or missing timestamps with conflicting states/labels: do not guess.
    return {
        "state": "revoked",
        "label": None,
        "previous_label": existing.get("label") or incoming.get("label"),
        "source": "incremental_manifest",
        "confirmed_at": "",
        "revoked_at": "",
        "event_ts": old_ts or new_ts or "",
        "history_count": max(existing.get("history_count", 0), incoming.get("history_count", 0)),
        "ambiguous_duplicate": True,
        "raw_key": incoming.get("raw_key"),
        "_order": incoming.get("_order", 0),
    }


def _empty_manifest_import() -> dict[str, Any]:
    return {
        "available": False,
        "valid": False,
        "path": str(_incremental_manifest_path()),
        "kind": None,
        "schema_version": None,
        "confirmations": [],
        "revocations": [],
        "confirmation_count": 0,
        "revocation_count": 0,
        "duplicate_activity_ids": [],
        "invalid_entry_count": 0,
        "warnings": [],
    }


def _load_incremental_manifest(manifest_path: Path | None = None) -> dict[str, Any]:
    """Read incremental.py's manifest shoe confirmations without ever writing it."""
    path = manifest_path or _incremental_manifest_path()
    result = _empty_manifest_import()
    result["path"] = str(path)
    if not path.exists():
        return result
    result["available"] = True
    if path.is_symlink() or not path.is_file():
        result["warnings"].append("incremental_manifest_not_regular_file")
        return result
    try:
        if path.stat().st_size > 10_000_000:
            result["warnings"].append("incremental_manifest_too_large")
            return result
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        result["warnings"].append("incremental_manifest_invalid_json")
        return result
    if not isinstance(data, dict):
        result["warnings"].append("incremental_manifest_invalid_root")
        return result
    result["kind"] = data.get("kind")
    result["schema_version"] = data.get("schema_version")
    if (
        data.get("kind") != INCREMENTAL_MANIFEST_KIND
        or data.get("schema_version") != INCREMENTAL_MANIFEST_SCHEMA
    ):
        result["warnings"].append("incremental_manifest_kind_or_schema_mismatch")
        return result
    shoe_confirmations = data.get("shoe_confirmations")
    if not isinstance(shoe_confirmations, dict):
        result["warnings"].append("incremental_manifest_shoe_confirmations_not_object")
        return result
    activities = data.get("activities") if isinstance(data.get("activities"), dict) else {}
    result["valid"] = True
    parsed_by_aid: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    invalid_entries = 0
    warnings: list[str] = []
    for order, (raw_key, raw_entry) in enumerate(shoe_confirmations.items()):
        aid = _canonical_aid(raw_key)
        if aid is None:
            invalid_entries += 1
            warnings.append("invalid_activity_id")
            continue
        parsed = _parse_manifest_confirmation(raw_entry)
        if parsed is None:
            invalid_entries += 1
            warnings.append(f"invalid_confirmation_entry:{aid}")
            continue
        parsed["activity_id"] = aid
        parsed["raw_key"] = str(raw_key)
        parsed["_order"] = order
        if aid in parsed_by_aid:
            duplicates.add(aid)
            parsed_by_aid[aid] = _choose_manifest_duplicate(parsed_by_aid[aid], parsed)
        else:
            parsed_by_aid[aid] = parsed
    evidence_ref_base = _display_evidence_ref(path)
    for aid in sorted(parsed_by_aid):
        parsed = parsed_by_aid[aid]
        ref = f"{evidence_ref_base}#shoe_confirmations/{aid}"
        if parsed["state"] == "confirmed" and parsed.get("label"):
            entry = activities.get(str(aid))
            if entry is None:
                entry = activities.get(aid)
            meta = _manifest_activity_meta(entry, path)
            distance_m = meta.get("distance_m")
            result["confirmations"].append({
                "activity_id": aid,
                "activity_date": meta.get("activity_date"),
                "activity_name": meta.get("activity_name"),
                "activity_type": meta.get("activity_type"),
                "shoe_label": parsed["label"],
                "distance_m": round(float(distance_m), 5) if distance_m is not None else None,
                "distance_km": _km_from_m(distance_m) if distance_m is not None else None,
                "source": parsed.get("source") or "incremental_manifest",
                "confirmed_at": parsed.get("confirmed_at") or None,
                "evidence_ref": ref,
                "metadata_source": meta.get("metadata_source"),
                "history_count": parsed.get("history_count", 0),
                "symptoms": [],
                "wear_notes": "",
                "counted_in_local_ledger": False,
            })
        else:
            result["revocations"].append({
                "activity_id": aid,
                "previous_label": parsed.get("previous_label"),
                "revoked_at": parsed.get("revoked_at") or None,
                "source": parsed.get("source"),
                "ambiguous_duplicate": bool(parsed.get("ambiguous_duplicate")),
                "evidence_ref": ref,
            })
            if parsed.get("ambiguous_duplicate"):
                warnings.append(f"duplicate_activity_id_conflict:{aid}")
    result["invalid_entry_count"] = invalid_entries
    result["duplicate_activity_ids"] = sorted(duplicates)
    result["confirmation_count"] = len(result["confirmations"])
    result["revocation_count"] = len(result["revocations"])
    # Stable de-duplicated warning list.
    seen = set()
    result["warnings"] = [w for w in warnings if not (w in seen or seen.add(w))]
    return result


def _manifest_public(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "available": bool(manifest.get("available")),
        "valid": bool(manifest.get("valid")),
        "path": manifest.get("path"),
        "confirmation_count": manifest.get("confirmation_count", 0),
        "revocation_count": manifest.get("revocation_count", 0),
        "duplicate_activity_ids": list(manifest.get("duplicate_activity_ids") or []),
        "invalid_entry_count": manifest.get("invalid_entry_count", 0),
        "warnings": list(manifest.get("warnings") or []),
    }


def _match_archive_shoe(label: str, catalog: dict[str, Any]) -> dict[str, Any] | None:
    target = _compact_label(label)
    if len(target) < 4:
        return None
    scored: list[tuple[int, dict[str, Any]]] = []
    for shoe in catalog["shoes"]:
        best = 0
        for text in (shoe.get("name"), shoe.get("full_name")):
            candidate = _compact_label(text or "")
            if len(candidate) < 3:
                continue
            match = SequenceMatcher(None, target, candidate).find_longest_match(
                0, len(target), 0, len(candidate)
            )
            score = match.size
            if candidate in target or target in candidate:
                score = max(score, min(len(candidate), len(target)))
            best = max(best, score)
        if best >= 4:
            scored.append((best, shoe))
    if not scored:
        return None
    scored.sort(key=lambda entry: (entry[0], entry[1]["uuid"]), reverse=True)
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


def _manifest_confirmation_public(
    item: dict[str, Any],
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    shoe_uuid = None
    shoe_name = item["shoe_label"]
    if catalog is not None:
        matched = _match_archive_shoe(item["shoe_label"], catalog)
        if matched:
            shoe_uuid = matched["uuid"]
            shoe_name = matched["label"]
    return {
        "activity_id": item["activity_id"],
        "activity_date": item.get("activity_date"),
        "activity_name": item.get("activity_name"),
        "activity_type": item.get("activity_type"),
        "shoe_uuid": shoe_uuid,
        "shoe_name": shoe_name,
        "shoe_label": item["shoe_label"],
        "distance_m": item.get("distance_m"),
        "distance_km": item.get("distance_km"),
        "symptoms": [],
        "wear_notes": "",
        "source": item.get("source"),
        "evidence_ref": item.get("evidence_ref"),
        "ledger_origin": "incremental_manifest",
        "origin_event_id": None,
        "confirmed_at": item.get("confirmed_at"),
        "confirmation_history_count": item.get("history_count", 0),
        "metadata_source": item.get("metadata_source"),
    }


def _merge_confirmations(
    state: dict[str, Any],
    archived: list[dict[str, Any]],
    catalog: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Merge confirmations with strict precedence and no double counting.

    Precedence: latest local event (confirmation or revocation) > incremental.py
    manifest (active confirmation or revocation tombstone) > archived structured
    evidence. Activity IDs are integer-canonicalized, so duplicate IDs across
    sources are merged once.
    """
    manifest = manifest or _empty_manifest_import()
    local_states = _local_activity_states(state)
    merged: dict[int, dict[str, Any]] = {}
    blocked: set[int] = set()
    for activity_id, event in local_states.items():
        if event.get("kind") == "confirmation":
            merged[activity_id] = dict(
                event, ledger_origin="local", origin_event_id=event.get("event_id")
            )
        elif event.get("kind") == "revocation":
            blocked.add(activity_id)
    for revocation in manifest.get("revocations", []):
        aid = revocation.get("activity_id")
        if type(aid) is int and aid not in local_states:
            blocked.add(aid)
    for item in manifest.get("confirmations", []):
        aid = item.get("activity_id")
        if type(aid) is not int or aid in merged or aid in blocked:
            continue
        merged[aid] = _manifest_confirmation_public(item, catalog)
    for item in archived:
        aid = _canonical_aid(item.get("activity_id"))
        if aid is None or aid in merged or aid in blocked:
            continue
        shoe_uuid = None
        shoe_name = item["shoe_label"]
        if catalog is not None:
            matched = _match_archive_shoe(item["shoe_label"], catalog)
            if matched:
                shoe_uuid = matched["uuid"]
                shoe_name = matched["label"]
        merged[aid] = {
            "activity_id": aid,
            "activity_date": item.get("activity_date"),
            "activity_name": None,
            "shoe_uuid": shoe_uuid,
            "shoe_name": shoe_name,
            "distance_m": item["distance_m"],
            "distance_km": item["distance_km"],
            "symptoms": list(item.get("symptoms") or []),
            "wear_notes": item.get("wear_notes") or "",
            "source": "archived_structured_evidence",
            "evidence_ref": item.get("evidence_ref"),
            "ledger_origin": "archived_structured_evidence",
            "origin_event_id": None,
            "confirmed_at": None,
            "user_confirmation_excerpt": item.get("user_confirmation_excerpt"),
        }
    return _sorted_confirmations(list(merged.values()))


def _normalize_event_public(event: dict[str, Any], origin: str = "local") -> dict[str, Any]:
    context = event.get("confirmation_context") if isinstance(event.get("confirmation_context"), dict) else {}
    symptoms = event.get("symptoms")
    if not isinstance(symptoms, list):
        symptoms = context.get("symptoms") if isinstance(context.get("symptoms"), list) else []
    wear_notes = event.get("wear_notes")
    if not isinstance(wear_notes, str):
        wear_notes = context.get("wear_notes") if isinstance(context.get("wear_notes"), str) else ""
    return {
        "activity_id": event.get("activity_id"),
        "activity_date": event.get("activity_date") or context.get("activity_date"),
        "activity_name": event.get("activity_name") or context.get("activity_name"),
        "shoe_uuid": event.get("shoe_uuid"),
        "shoe_name": event.get("shoe_name"),
        "distance_m": event.get("distance_m"),
        "distance_km": event.get("distance_km"),
        "activity_distance_m": event.get("activity_distance_m"),
        "distance_basis": event.get("distance_basis"),
        "symptoms": list(symptoms),
        "wear_notes": wear_notes,
        "source": event.get("source"),
        "evidence_ref": event.get("evidence_ref"),
        "confirmed_at": event.get("recorded_at"),
        "ledger_origin": origin,
        "origin_event_id": event.get("event_id"),
    }


def _aggregate_by_shoe(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for entry in entries:
        uuid = entry.get("shoe_uuid")
        if uuid:
            key = f"uuid:{uuid}"
        else:
            key = f"label:{_compact_label(entry.get('shoe_name')) or 'unknown'}"
        group = groups.get(key)
        if group is None:
            group = {
                "shoe_uuid": uuid,
                "shoe_name": entry.get("shoe_name") or "unknown",
                "confirmed_run_count": 0,
                "confirmed_distance_m": 0.0,
                "confirmed_distance_km": 0.0,
                "last_confirmed_date": None,
                "activity_ids": [],
                "ledger_origins": [],
                "symptom_note_count": 0,
                "wear_note_count": 0,
            }
            groups[key] = group
        group["confirmed_run_count"] += 1
        distance_m = float(entry.get("distance_m") or 0.0)
        group["confirmed_distance_m"] += distance_m
        group["activity_ids"].append(entry.get("activity_id"))
        if entry.get("activity_date") and (
            group["last_confirmed_date"] is None or entry["activity_date"] > group["last_confirmed_date"]
        ):
            group["last_confirmed_date"] = entry["activity_date"]
        origin = entry.get("ledger_origin")
        if origin and origin not in group["ledger_origins"]:
            group["ledger_origins"].append(origin)
        if entry.get("symptoms"):
            group["symptom_note_count"] += len(entry["symptoms"])
        if entry.get("wear_notes"):
            group["wear_note_count"] += 1
    result: list[dict[str, Any]] = []
    for group in groups.values():
        group["confirmed_distance_m"] = round(group["confirmed_distance_m"], 5)
        group["confirmed_distance_km"] = _km_from_m(group["confirmed_distance_m"])
        group["activity_ids"] = sorted(set(group["activity_ids"]), reverse=True)
        result.append(group)
    result.sort(key=lambda item: (item["confirmed_distance_m"], str(item.get("last_confirmed_date") or "")), reverse=True)
    return result


def _local_totals_for_shoe(state: dict[str, Any], shoe_uuid: str) -> dict[str, Any]:
    entries = [
        dict(event, ledger_origin="local")
        for event in _active_confirmations(state).values()
        if event.get("shoe_uuid") == shoe_uuid
    ]
    return {
        "runs": len(entries),
        "distance_m": round(sum(float(e.get("distance_m") or 0.0) for e in entries), 5),
        "distance_km": _km_from_m(sum(float(e.get("distance_m") or 0.0) for e in entries)),
    }


def _combined_totals_for_shoe(
    state: dict[str, Any],
    archived: list[dict[str, Any]],
    catalog: dict[str, Any],
    shoe_uuid: str,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entries = [
        item for item in _merge_confirmations(state, archived, catalog, manifest)
        if item.get("shoe_uuid") == shoe_uuid
    ]
    distance_m = sum(float(item.get("distance_m") or 0.0) for item in entries)
    return {"runs": len(entries), "distance_m": round(distance_m, 5), "distance_km": _km_from_m(distance_m)}


# ---------------------------------------------------------------------------
# Read actions


def _action_list(client: Any, *, include_stats: bool) -> dict[str, Any]:
    catalog = _fetch_catalog(client, include_stats=include_stats, include_notes=True)
    state = _load_state()
    local_active = _active_confirmations(state)
    local_by_shoe: dict[str, list[dict[str, Any]]] = {}
    for event in local_active.values():
        local_by_shoe.setdefault(event.get("shoe_uuid"), []).append(event)
    preferences = _latest_preferences(state)
    usage_tags = _latest_shoe_usage_tags(state)
    preferred_by_shoe: dict[str, list[str]] = {}
    for training_type in TRAINING_TYPES:
        pref = preferences.get(training_type)
        if pref and not pref.get("cleared") and pref.get("shoe_uuid"):
            preferred_by_shoe.setdefault(pref["shoe_uuid"], []).append(training_type)
    shoes_out: list[dict[str, Any]] = []
    for shoe in catalog["shoes"]:
        public = _public_gear(shoe)
        entries = local_by_shoe.get(shoe["uuid"], [])
        total_m = sum(float(event.get("distance_m") or 0.0) for event in entries)
        public["local_confirmed_run_count"] = len(entries)
        public["local_confirmed_distance_km"] = _km_from_m(total_m)
        tag_event = usage_tags.get(shoe["uuid"])
        public["usage_tags"] = list(tag_event.get("tags") or []) if tag_event else []
        public["preferred_for"] = preferred_by_shoe.get(shoe["uuid"], [])
        public["wear_inferred"] = False
        shoes_out.append(public)
    non_shoes = [_public_gear(item) for item in catalog["gear"] if not item["is_shoe"]]
    defaults: dict[str, list[dict[str, Any]]] = {}
    for activity_type, uuids in catalog["defaults_by_activity"].items():
        defaults[activity_type] = [
            {
                "uuid": uuid,
                "label": (catalog["by_uuid"].get(uuid) or {}).get("label") or uuid,
                "is_shoe": bool((catalog["by_uuid"].get(uuid) or {}).get("is_shoe")),
                "in_catalog": uuid in catalog["by_uuid"],
            }
            for uuid in uuids
        ]
    return {
        "status": "ok",
        "source": "garmin_connect_read_only",
        "gear_count": len(catalog["gear"]),
        "shoe_count": len(shoes_out),
        "non_shoe_count": len(non_shoes),
        "shoes": shoes_out,
        "non_shoe_gear": non_shoes,
        "defaults": defaults,
        "running_defaults": {key: defaults[key] for key in defaults if key in RUNNING_ACTIVITY_TYPE_SET},
        "v2_notes_error": catalog.get("v2_notes_error"),
        "garmin_stats_available": include_stats,
        "mileage_basis": "confirmed_local_ledger_only",
        "wear_inferred": False,
        "note": (
            "Garmin gear statistics and defaults are association data, not confirmed actual wear. "
            "Only explicit local confirmations are counted as mileage."
        ),
    }


def _public_confirmation_for_activity(
    state: dict[str, Any],
    archived: list[dict[str, Any]],
    manifest: dict[str, Any],
    catalog: dict[str, Any],
    activity_id: int,
) -> dict[str, Any]:
    local_state = _local_activity_states(state).get(activity_id)
    local_public = (
        _normalize_event_public(local_state, "local")
        if local_state is not None and local_state.get("kind") == "confirmation"
        else None
    )
    local_revoked = bool(
        local_state is not None and local_state.get("kind") == "revocation"
    )
    manifest_public: dict[str, Any] | None = None
    for item in manifest.get("confirmations", []):
        if item.get("activity_id") == activity_id:
            manifest_public = _manifest_confirmation_public(item, catalog)
            break
    manifest_revoked = any(
        item.get("activity_id") == activity_id
        for item in manifest.get("revocations", [])
    )
    archive_public: dict[str, Any] | None = None
    for item in archived:
        if item["activity_id"] != activity_id:
            continue
        matched = _match_archive_shoe(item["shoe_label"], catalog)
        archive_public = {
            "activity_id": activity_id,
            "activity_date": item.get("activity_date"),
            "activity_name": None,
            "shoe_uuid": matched["uuid"] if matched else None,
            "shoe_name": matched["label"] if matched else item["shoe_label"],
            "distance_m": item["distance_m"],
            "distance_km": item["distance_km"],
            "symptoms": list(item.get("symptoms") or []),
            "wear_notes": item.get("wear_notes") or "",
            "source": "archived_structured_evidence",
            "evidence_ref": item.get("evidence_ref"),
            "ledger_origin": "archived_structured_evidence",
            "confirmed_at": None,
            "user_confirmation_excerpt": item.get("user_confirmation_excerpt"),
        }
        break
    if local_public is not None:
        confirmed, source = local_public, "local"
    elif local_revoked:
        confirmed, source = None, None
    elif manifest_public is not None:
        confirmed, source = manifest_public, "incremental_manifest"
    elif manifest_revoked:
        confirmed, source = None, None
    elif archive_public is not None:
        confirmed, source = archive_public, "archived_structured_evidence"
    else:
        confirmed, source = None, None
    return {
        "local_confirmation": local_public,
        "local_revoked": local_revoked,
        "incremental_manifest_confirmation": manifest_public,
        "incremental_manifest_revoked": manifest_revoked,
        "archived_evidence_confirmation": archive_public,
        "confirmed_actual_shoe": confirmed,
        "confirmed_source": source,
    }


def _action_inspect_activity(client: Any, activity_id: int) -> dict[str, Any]:
    activity_id = _require_activity_id(activity_id)
    catalog = _fetch_catalog(client, include_stats=False, include_notes=True)
    activity = _fetch_activity(client, activity_id)
    associated = _fetch_activity_gear(client, activity_id, catalog)
    state = _load_state()
    archived = _load_archived_evidence()
    manifest = _load_incremental_manifest()
    confirmation_info = _public_confirmation_for_activity(
        state, archived, manifest, catalog, activity_id
    )
    confirmed = confirmation_info["confirmed_actual_shoe"]
    defaults = _default_uuids_for_activity(catalog, activity["activity_type"])
    confirmed_uuid = confirmed.get("shoe_uuid") if confirmed else None
    public_associated: list[dict[str, Any]] = []
    suspect: list[str] = []
    for item in associated:
        is_default = bool(
            item["uuid"] and item["uuid"] in defaults
        )
        confirmed_same = bool(item["is_shoe"] and confirmed_uuid == item["uuid"])
        suspect_default = bool(is_default and item["is_shoe"] and not confirmed_same)
        if suspect_default and item["uuid"] not in suspect:
            suspect.append(item["uuid"])
        entry = _public_gear_link(item)
        entry.update({
            "is_default_for_activity_type": is_default,
            "suspect_default": suspect_default,
            "confirmed_as_actual_shoe": confirmed_same,
        })
        public_associated.append(entry)
    return {
        "status": "ok",
        "activity": activity,
        "associated_gear": public_associated,
        "shoe_associations": [item for item in public_associated if item["is_shoe"]],
        "non_shoe_associations": [item for item in public_associated if item["classification"] == "non_shoe"],
        "unclassified_associations": [item for item in public_associated if item["classification"] == "unclassified"],
        "defaults_for_activity_type": [
            {
                "uuid": uuid,
                "label": (catalog["by_uuid"].get(uuid) or {}).get("label") or uuid,
                "is_shoe": bool((catalog["by_uuid"].get(uuid) or {}).get("is_shoe")),
            }
            for uuid in defaults
        ],
        "suspect_default_associations": suspect,
        "local_confirmation": confirmation_info["local_confirmation"],
        "local_revocation_recorded": confirmation_info["local_revoked"],
        "incremental_manifest_confirmation": confirmation_info["incremental_manifest_confirmation"],
        "incremental_manifest_revocation_recorded": confirmation_info["incremental_manifest_revoked"],
        "archived_evidence_confirmation": confirmation_info["archived_evidence_confirmation"],
        "confirmed_actual_shoe": confirmed,
        "confirmed_source": confirmation_info["confirmed_source"],
        "incremental_manifest": _manifest_public(manifest),
        "wear_confirmed": confirmed is not None,
        "confirmed_mileage_km": confirmed.get("distance_km") if confirmed else None,
        "garmin_activity_distance_km": activity.get("distance_km"),
        "mileage_basis": "explicit_confirmations_only",
        "wear_inferred": False,
        "note": (
            "A Garmin gear association is not proof of actual wear. Only default-gear "
            "associations not backed by a confirmation are flagged as suspect; non-default "
            "associations are left unflagged but still remain unconfirmed."
        ),
    }


def _action_ledger(*, limit: int, activity_filter: int | None) -> dict[str, Any]:
    state = _load_state()
    archived = _load_archived_evidence()
    manifest = _load_incremental_manifest()
    merged = _merge_confirmations(state, archived, None, manifest)
    if activity_filter is not None:
        merged = [item for item in merged if item.get("activity_id") == activity_filter]
    local_states = _local_activity_states(state)
    manifest_active_ids = {item["activity_id"] for item in manifest.get("confirmations", [])}
    manifest_revoked_ids = {item["activity_id"] for item in manifest.get("revocations", [])}
    archived_overridden_local = sum(
        1 for item in archived if item["activity_id"] in local_states
    )
    archived_overridden_any = sum(
        1 for item in archived
        if item["activity_id"] in local_states
        or item["activity_id"] in manifest_active_ids
        or item["activity_id"] in manifest_revoked_ids
    )
    manifest_overridden_local = sum(
        1 for item in manifest.get("confirmations", [])
        if item["activity_id"] in local_states
    ) + sum(
        1 for item in manifest.get("revocations", [])
        if item["activity_id"] in local_states
    )
    by_shoe = _aggregate_by_shoe(merged)
    total_m = sum(float(item.get("distance_m") or 0.0) for item in merged)
    missing_distance_count = sum(1 for item in merged if item.get("distance_m") is None)
    entries_out = []
    for item in merged[:limit]:
        public = {
            "activity_id": item.get("activity_id"),
            "activity_date": item.get("activity_date"),
            "activity_name": item.get("activity_name"),
            "activity_type": item.get("activity_type"),
            "shoe_uuid": item.get("shoe_uuid"),
            "shoe_name": item.get("shoe_name"),
            "distance_m": item.get("distance_m"),
            "distance_km": item.get("distance_km"),
            "distance_missing": item.get("distance_m") is None,
            "symptoms": list(item.get("symptoms") or []),
            "wear_notes": item.get("wear_notes") or "",
            "source": item.get("source"),
            "evidence_ref": item.get("evidence_ref"),
            "confirmed_at": item.get("confirmed_at"),
            "ledger_origin": item.get("ledger_origin"),
        }
        if item.get("metadata_source"):
            public["metadata_source"] = item.get("metadata_source")
        entries_out.append(public)
    return {
        "status": "ok",
        "source": "local_confirmed_ledger_plus_incremental_manifest_and_archived_structured_evidence",
        "ledger_path": str(_ledger_path()),
        "local_ledger_event_count": len(state.get("events", [])),
        "local_confirmed_run_count": len(_active_confirmations(state)),
        "incremental_manifest": _manifest_public(manifest),
        "incremental_manifest_confirmations": [
            {
                "activity_id": item["activity_id"],
                "activity_date": item.get("activity_date"),
                "activity_name": item.get("activity_name"),
                "activity_type": item.get("activity_type"),
                "shoe_label": item.get("shoe_label"),
                "distance_m": item.get("distance_m"),
                "distance_km": item.get("distance_km"),
                "source": item.get("source"),
                "confirmed_at": item.get("confirmed_at"),
                "evidence_ref": item.get("evidence_ref"),
            }
            for item in manifest.get("confirmations", [])
        ],
        "incremental_manifest_revocations": list(manifest.get("revocations", [])),
        "incremental_manifest_overridden_by_local_event_count": manifest_overridden_local,
        "archived_evidence_count": len(archived),
        "archived_evidence_overridden_by_local_count": archived_overridden_local,
        "archived_evidence_overridden_by_local_or_manifest_count": archived_overridden_any,
        "confirmed_run_count": len(merged),
        "missing_mileage_distance_count": missing_distance_count,
        "confirmed_distance_m": round(total_m, 5),
        "confirmed_distance_km": _km_from_m(total_m),
        "by_shoe": by_shoe,
        "confirmed_entries": entries_out,
        "truncated": len(merged) > len(entries_out),
        "archived_evidence": archived,
        "mileage_basis": "explicit_confirmations_only",
        "wear_inferred": False,
        "policy": (
            "Only explicit confirmations (local ledger, explicit incremental.py manifest "
            "confirmations, or bounded structured archive evidence) count as confirmed mileage. "
            "Local events override manifest/archive for the same activity; manifest revocations "
            "and local revocations suppress imported confirmations. Duplicate activity IDs are "
            "merged once. Garmin defaults, associations and stats are never added automatically. "
            "Wear is not inferred from mileage."
        ),
    }


def _action_history(client: Any, gear_uuid: Any, gear_name: Any, *, limit: int) -> dict[str, Any]:
    catalog = _fetch_catalog(client, include_stats=False, include_notes=True)
    shoe = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=False)
    raw_activities = client.get_gear_activities(shoe["uuid"], limit=limit)
    if isinstance(raw_activities, dict):
        raw_activities = _raw_list(raw_activities, ("activities", "activityList", "items"))
    if not isinstance(raw_activities, list):
        raw_activities = []
    state = _load_state()
    archived = _load_archived_evidence()
    manifest = _load_incremental_manifest()
    merged = _merge_confirmations(state, archived, catalog, manifest)
    confirmations_by_activity = {item["activity_id"]: item for item in merged}
    shoe_confirmations = [item for item in merged if item.get("shoe_uuid") == shoe["uuid"]]
    confirmed_total_m = sum(float(item.get("distance_m") or 0.0) for item in shoe_confirmations)
    associated: list[dict[str, Any]] = []
    associated_total_m = 0.0
    suspect_count = 0
    confirmed_match_count = 0
    for raw in raw_activities[:limit]:
        if not isinstance(raw, dict):
            continue
        act = _normalize_activity(raw)
        aid = act.get("activity_id")
        if not aid:
            continue
        distance = act.get("distance_m")
        if isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance >= 0:
            associated_total_m += float(distance)
        confirmation = confirmations_by_activity.get(aid)
        is_default = _is_default_association(catalog, act.get("activity_type"), shoe["uuid"])
        confirmed_same = bool(confirmation and confirmation.get("shoe_uuid") == shoe["uuid"])
        confirmed_other = bool(confirmation and confirmation.get("shoe_uuid") != shoe["uuid"])
        suspect_default = bool(is_default and not confirmed_same)
        if suspect_default:
            suspect_count += 1
        if confirmed_same:
            confirmed_match_count += 1
            status = "confirmed_match"
        elif suspect_default:
            status = "suspect_default_association"
        elif is_default:
            status = "default_association"
        else:
            status = "non_default_association_not_in_confirmed_ledger"
        entry = {
            "activity_id": aid,
            "name": act.get("name"),
            "date": act.get("date"),
            "start_time_local": act.get("start_time_local"),
            "distance_m": distance,
            "distance_km": act.get("distance_km"),
            "activity_type": act.get("activity_type"),
            "is_default_for_activity_type": is_default,
            "suspect_default": suspect_default,
            "association_status": status,
            "wear_confirmed": confirmed_same,
            "confirmed_actual_shoe": {
                "shoe_uuid": confirmation.get("shoe_uuid"),
                "shoe_name": confirmation.get("shoe_name"),
                "ledger_origin": confirmation.get("ledger_origin"),
                "distance_km": confirmation.get("distance_km"),
            } if confirmation else None,
            "confirmed_other_shoe": confirmed_other,
        }
        associated.append(entry)
    local_notes: list[dict[str, Any]] = []
    for event in state.get("events", []):
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "confirmation" and event.get("shoe_uuid") == shoe["uuid"]:
            context = event.get("confirmation_context")
            symptoms = event.get("symptoms")
            if not isinstance(symptoms, list) and isinstance(context, dict):
                symptoms = context.get("symptoms")
            wear_notes = event.get("wear_notes")
            if not isinstance(wear_notes, str) and isinstance(context, dict):
                wear_notes = context.get("wear_notes")
            for symptom in symptoms or []:
                local_notes.append({
                    "note_type": "symptom",
                    "text": symptom,
                    "activity_id": event.get("activity_id"),
                    "date": event.get("activity_date"),
                    "source": event.get("source"),
                    "origin": "confirmation",
                })
            if isinstance(wear_notes, str) and wear_notes:
                local_notes.append({
                    "note_type": "wear",
                    "text": wear_notes,
                    "activity_id": event.get("activity_id"),
                    "date": event.get("activity_date"),
                    "source": event.get("source"),
                    "origin": "confirmation",
                })
        elif event.get("kind") == "note" and event.get("shoe_uuid") == shoe["uuid"]:
            local_notes.append({
                "note_type": event.get("note_type") or "general",
                "text": event.get("text"),
                "activity_id": event.get("activity_id"),
                "date": event.get("note_date") or _date_or_none(event.get("recorded_at")),
                "source": event.get("source"),
                "origin": "note",
            })
    return {
        "status": "ok",
        "shoe": _public_shoe(shoe),
        "summary": {
            "garmin_associated_run_count": len(associated),
            "garmin_associated_distance_km_not_confirmed": round(associated_total_m / 1000.0, 5),
            "confirmed_run_count": len(shoe_confirmations),
            "confirmed_distance_m": round(confirmed_total_m, 5),
            "confirmed_distance_km": _km_from_m(confirmed_total_m),
            "confirmed_match_with_garmin_association_count": confirmed_match_count,
            "suspect_default_association_count": suspect_count,
            "local_confirmed_run_count": sum(
                1 for item in shoe_confirmations if item.get("ledger_origin") == "local"
            ),
            "archived_evidence_confirmed_run_count": sum(
                1 for item in shoe_confirmations
                if item.get("ledger_origin") == "archived_structured_evidence"
            ),
        },
        "garmin_associated_activities": associated,
        "confirmed_entries": [
            {
                "activity_id": item.get("activity_id"),
                "activity_date": item.get("activity_date"),
                "activity_name": item.get("activity_name"),
                "shoe_uuid": item.get("shoe_uuid"),
                "shoe_name": item.get("shoe_name"),
                "distance_m": item.get("distance_m"),
                "distance_km": item.get("distance_km"),
                "symptoms": list(item.get("symptoms") or []),
                "wear_notes": item.get("wear_notes") or "",
                "source": item.get("source"),
                "evidence_ref": item.get("evidence_ref"),
                "ledger_origin": item.get("ledger_origin"),
                "confirmed_at": item.get("confirmed_at"),
            }
            for item in shoe_confirmations
        ],
        "local_notes": local_notes,
        "garmin_gear_notes": shoe.get("notes"),
        "incremental_manifest": _manifest_public(manifest),
        "mileage_basis": "explicit_confirmations_only",
        "wear_inferred": False,
        "note": (
            "Garmin-associated activity distance is shown separately and is not confirmed mileage. "
            "Only default-gear associations without a matching confirmation are flagged as suspect. "
            "Local events override incremental manifest/archive evidence; manifest and local "
            "revocations suppress imported confirmations."
        ),
    }


def _running_type_from_raw(raw: dict[str, Any]) -> str | None:
    return _activity_type_key(raw)


def _window_confirmed_notes(
    confirmations: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    start_iso: str,
    end_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    wear: list[dict[str, Any]] = []
    symptom: list[dict[str, Any]] = []
    general: list[dict[str, Any]] = []

    def in_window(day: Any) -> bool:
        return isinstance(day, str) and start_iso <= day <= end_iso

    for item in confirmations:
        day = item.get("activity_date")
        if not in_window(day):
            continue
        base = {
            "activity_id": item.get("activity_id"),
            "activity_date": day,
            "shoe_uuid": item.get("shoe_uuid"),
            "shoe_name": item.get("shoe_name"),
            "source": item.get("source"),
            "evidence_ref": item.get("evidence_ref"),
            "ledger_origin": item.get("ledger_origin"),
        }
        for text in item.get("symptoms") or []:
            if isinstance(text, str) and text.strip():
                symptom.append({**base, "note_type": "symptom", "text": text.strip()})
        wear_text = item.get("wear_notes")
        if isinstance(wear_text, str) and wear_text.strip():
            wear.append({**base, "note_type": "wear", "text": wear_text.strip()})
    for event in notes:
        day = event.get("note_date") or _date_or_none(event.get("recorded_at"))
        if not in_window(day):
            continue
        entry = {
            "note_id": event.get("event_id"),
            "activity_id": event.get("activity_id"),
            "activity_date": day,
            "shoe_uuid": event.get("shoe_uuid"),
            "shoe_name": event.get("shoe_name"),
            "note_type": event.get("note_type") or "general",
            "text": event.get("text"),
            "source": event.get("source"),
            "evidence_ref": event.get("evidence_ref"),
            "ledger_origin": "local_note",
        }
        if entry["note_type"] == "symptom":
            symptom.append(entry)
        elif entry["note_type"] == "wear":
            wear.append(entry)
        else:
            general.append(entry)
    return wear, symptom, general


def _action_recent(
    client: Any,
    *,
    days: int,
    limit: int,
    as_of: Any,
) -> dict[str, Any]:
    if as_of:
        end_iso = _parse_iso_date(as_of, "invalid_as_of_date")
    else:
        end_iso = _now().date().isoformat()
    end_date = date.fromisoformat(end_iso)
    start_date = end_date - timedelta(days=days - 1)
    start_iso = start_date.isoformat()
    catalog = _fetch_catalog(client, include_stats=False, include_notes=True)
    state = _load_state()
    archived = _load_archived_evidence()
    manifest = _load_incremental_manifest()
    merged_confirmations = _merge_confirmations(state, archived, catalog, manifest)
    confirmations_by_activity = {item["activity_id"]: item for item in merged_confirmations}
    all_notes = _note_events(state)

    raw_activities = client.get_activities_by_date(start_iso, end_iso)
    if isinstance(raw_activities, dict):
        raw_activities = _raw_list(raw_activities, ("activities", "activityList", "items"))
    if not isinstance(raw_activities, list):
        raw_activities = []
    running_raw: list[dict[str, Any]] = []
    skipped_non_running = 0
    skipped_undated = 0
    for raw in raw_activities:
        if not isinstance(raw, dict):
            continue
        activity_type = _running_type_from_raw(raw)
        if activity_type not in RUNNING_ACTIVITY_TYPE_SET:
            skipped_non_running += 1
            continue
        normalized = _normalize_activity(raw)
        if not normalized.get("activity_id") or not normalized.get("date"):
            skipped_undated += 1
            continue
        if not (start_iso <= normalized["date"] <= end_iso):
            continue
        running_raw.append(normalized)
    running_raw.sort(
        key=lambda item: (item.get("start_time_local") or "", item.get("activity_id") or 0),
        reverse=True,
    )
    total_running_in_window = len(running_raw)
    selected = running_raw[:limit]

    # Aggregation slots keyed by uuid or unresolved archive label.
    rotation_map: dict[str, dict[str, Any]] = {}

    def rotation_key(shoe_uuid: str | None, shoe_name: str) -> str:
        if shoe_uuid:
            return f"uuid:{shoe_uuid}"
        return f"label:{_compact_label(shoe_name) or 'unknown'}"

    def ensure_rotation(
        shoe_uuid: str | None,
        shoe_name: str,
        *,
        origin: str | None = None,
    ) -> dict[str, Any]:
        key = rotation_key(shoe_uuid, shoe_name)
        if key not in rotation_map:
            gear_item = catalog["by_uuid"].get(shoe_uuid) if shoe_uuid else None
            rotation_map[key] = {
                "shoe_uuid": shoe_uuid,
                "shoe_name": gear_item["label"] if gear_item else (shoe_name or "unknown"),
                "is_active_gear": (
                    gear_item.get("status") == "active" if gear_item is not None else None
                ),
                "confirmed_run_count": 0,
                "confirmed_distance_m": 0.0,
                "confirmed_distance_km": 0.0,
                "confirmed_share_of_window_mileage": None,
                "last_confirmed_date": None,
                "confirmed_activity_ids": [],
                "garmin_associated_run_count": 0,
                "garmin_associated_distance_m": 0.0,
                "garmin_associated_distance_km_not_confirmed": 0.0,
                "garmin_associated_activity_ids": [],
                "suspect_default_association_count": 0,
                "suspect_default_activity_ids": [],
                "confirmed_total_distance_km": 0.0,
                "confirmed_total_run_count": 0,
                "user_max_distance_km": gear_item.get("max_distance_km") if gear_item else None,
                "user_limit_used_pct": None,
                "user_limit_reached": None,
                "garmin_gear_notes": gear_item.get("notes") if gear_item else None,
                "local_notes": [],
                "wear_notes": [],
                "symptom_notes": [],
                "general_notes": [],
                "ledger_origins": [],
            }
        rotation = rotation_map[key]
        if origin and origin not in rotation["ledger_origins"]:
            rotation["ledger_origins"].append(origin)
        return rotation

    activities_out: list[dict[str, Any]] = []
    association_errors: list[dict[str, Any]] = []
    suspect_activity_ids: list[int] = []
    suspect_shoe_uuids: list[str] = []
    suspect_count = 0
    unconfirmed_count = 0
    for act in selected:
        aid = act["activity_id"]
        try:
            associated = _fetch_activity_gear(client, aid, catalog)
            association_error = None
        except Exception as exc:
            association_error = _error_category(exc)
            if association_error in ("auth_expired_or_rejected", "rate_limited"):
                raise
            associated = []
            association_errors.append({"activity_id": aid, "error_type": association_error})
        confirmation = confirmations_by_activity.get(aid)
        confirmed_uuid = confirmation.get("shoe_uuid") if confirmation else None
        defaults = set(_default_uuids_for_activity(catalog, act.get("activity_type")))
        public_associated: list[dict[str, Any]] = []
        suspect_uuids: list[str] = []
        for item in associated:
            is_default = bool(item["uuid"] and item["uuid"] in defaults)
            confirmed_same = bool(item["is_shoe"] and confirmed_uuid == item["uuid"])
            suspect_default = bool(is_default and item["is_shoe"] and not confirmed_same)
            if suspect_default and item["uuid"]:
                suspect_count += 1
                if item["uuid"] not in suspect_uuids:
                    suspect_uuids.append(item["uuid"])
                if item["uuid"] not in suspect_shoe_uuids:
                    suspect_shoe_uuids.append(item["uuid"])
                if aid not in suspect_activity_ids:
                    suspect_activity_ids.append(aid)
            public_item = _public_gear_link(item)
            public_item.update({
                "is_default_for_activity_type": is_default,
                "suspect_default": suspect_default,
                "confirmed_as_actual_shoe": confirmed_same,
            })
            public_associated.append(public_item)
            if item["is_shoe"] and item["uuid"]:
                rotation = ensure_rotation(item["uuid"], item["label"])
                rotation["garmin_associated_run_count"] += 1
                rotation["garmin_associated_activity_ids"].append(aid)
                distance = act.get("distance_m")
                if isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance >= 0:
                    rotation["garmin_associated_distance_m"] += float(distance)
                if suspect_default:
                    rotation["suspect_default_association_count"] += 1
                    rotation["suspect_default_activity_ids"].append(aid)
        if confirmation:
            rotation = ensure_rotation(
                confirmation.get("shoe_uuid"), confirmation.get("shoe_name") or "unknown",
                origin=confirmation.get("ledger_origin"),
            )
            rotation["confirmed_run_count"] += 1
            rotation["confirmed_distance_m"] += float(confirmation.get("distance_m") or 0.0)
            rotation["confirmed_activity_ids"].append(aid)
            day = confirmation.get("activity_date") or act.get("date")
            if isinstance(day, str) and (
                rotation["last_confirmed_date"] is None or day > rotation["last_confirmed_date"]
            ):
                rotation["last_confirmed_date"] = day
        else:
            unconfirmed_count += 1
        activities_out.append({
            **act,
            "associated_gear": public_associated,
            "associated_shoes": [item for item in public_associated if item["is_shoe"]],
            "associated_non_shoe": [
                item for item in public_associated if item["classification"] == "non_shoe"
            ],
            "unclassified_associations": [
                item for item in public_associated if item["classification"] == "unclassified"
            ],
            "suspect_default_shoe_uuids": suspect_uuids,
            "wear_confirmed": confirmation is not None,
            "confirmed_actual_shoe": {
                "shoe_uuid": confirmation.get("shoe_uuid"),
                "shoe_name": confirmation.get("shoe_name"),
                "distance_m": confirmation.get("distance_m"),
                "distance_km": confirmation.get("distance_km"),
                "ledger_origin": confirmation.get("ledger_origin"),
                "symptoms": list(confirmation.get("symptoms") or []),
                "wear_notes": confirmation.get("wear_notes") or "",
                "source": confirmation.get("source"),
                "evidence_ref": confirmation.get("evidence_ref"),
            } if confirmation else None,
            "association_error": association_error,
        })

    # Add confirmed entries in window that were not in the fetched Garmin activity list.
    selected_ids = {act["activity_id"] for act in selected}
    for confirmation in merged_confirmations:
        day = confirmation.get("activity_date")
        if not (isinstance(day, str) and start_iso <= day <= end_iso):
            continue
        aid = confirmation["activity_id"]
        if aid in selected_ids:
            continue
        rotation = ensure_rotation(
            confirmation.get("shoe_uuid"), confirmation.get("shoe_name") or "unknown",
            origin=confirmation.get("ledger_origin"),
        )
        rotation["confirmed_run_count"] += 1
        rotation["confirmed_distance_m"] += float(confirmation.get("distance_m") or 0.0)
        rotation["confirmed_activity_ids"].append(aid)
        if rotation["last_confirmed_date"] is None or (day or "") > rotation["last_confirmed_date"]:
            rotation["last_confirmed_date"] = day

    # Confirmed totals all-time, limits, and notes.
    for rotation in rotation_map.values():
        uuid = rotation.get("shoe_uuid")
        if uuid:
            totals = _combined_totals_for_shoe(state, archived, catalog, uuid, manifest)
            rotation["confirmed_total_run_count"] = totals["runs"]
            rotation["confirmed_total_distance_km"] = totals["distance_km"]
            max_km = rotation.get("user_max_distance_km")
            if isinstance(max_km, (int, float)) and max_km > 0:
                rotation["user_limit_used_pct"] = round(
                    100.0 * rotation["confirmed_total_distance_km"] / max_km, 1
                )
                rotation["user_limit_reached"] = rotation["confirmed_total_distance_km"] >= max_km
        rotation["confirmed_distance_m"] = round(rotation["confirmed_distance_m"], 5)
        rotation["confirmed_distance_km"] = _km_from_m(rotation["confirmed_distance_m"])
        rotation["garmin_associated_distance_m"] = round(rotation["garmin_associated_distance_m"], 5)
        rotation["garmin_associated_distance_km_not_confirmed"] = _km_from_m(
            rotation["garmin_associated_distance_m"]
        )
        rotation["confirmed_activity_ids"] = sorted(set(rotation["confirmed_activity_ids"]), reverse=True)
        rotation["garmin_associated_activity_ids"] = sorted(
            set(rotation["garmin_associated_activity_ids"]), reverse=True
        )
        rotation["suspect_default_activity_ids"] = sorted(
            set(rotation["suspect_default_activity_ids"]), reverse=True
        )

    rotation_list = list(rotation_map.values())
    total_confirmed_m_window = sum(item["confirmed_distance_m"] for item in rotation_list)
    for rotation in rotation_list:
        if total_confirmed_m_window > 0:
            rotation["confirmed_share_of_window_mileage"] = round(
                rotation["confirmed_distance_m"] / total_confirmed_m_window, 4
            )
        rotation["confirmed_share_of_window_mileage"] = rotation["confirmed_share_of_window_mileage"]
    rotation_list.sort(
        key=lambda item: (
            item["confirmed_distance_m"],
            str(item.get("last_confirmed_date") or ""),
            item["garmin_associated_distance_m"],
        ),
        reverse=True,
    )

    wear_notes, symptom_notes, general_notes = _window_confirmed_notes(
        merged_confirmations, all_notes, start_iso, end_iso
    )
    for rotation in rotation_list:
        uuid = rotation["shoe_uuid"]
        for collection, target in (
            (wear_notes, "wear_notes"),
            (symptom_notes, "symptom_notes"),
            (general_notes, "general_notes"),
        ):
            for note in collection:
                if uuid and note.get("shoe_uuid") == uuid:
                    rotation[target].append(note)
                elif not uuid and note.get("shoe_uuid") is None and note.get("shoe_name") == rotation["shoe_name"]:
                    rotation[target].append(note)
        rotation["local_notes"] = (
            rotation["wear_notes"] + rotation["symptom_notes"] + rotation["general_notes"]
        )

    # Archived evidence view, resolved against the current catalog (read-only).
    archived_out: list[dict[str, Any]] = []
    for item in archived:
        matched = _match_archive_shoe(item["shoe_label"], catalog)
        archived_out.append({
            "activity_id": item["activity_id"],
            "activity_date": item.get("activity_date"),
            "shoe_label": item["shoe_label"],
            "resolved_shoe_uuid": matched["uuid"] if matched else None,
            "resolved_shoe_name": matched["label"] if matched else None,
            "distance_m": item["distance_m"],
            "distance_km": item["distance_km"],
            "symptoms": list(item.get("symptoms") or []),
            "wear_notes": item.get("wear_notes") or "",
            "evidence_ref": item.get("evidence_ref"),
            "within_window": bool(
                isinstance(item.get("activity_date"), str)
                and start_iso <= item["activity_date"] <= end_iso
            ),
            "overridden_by_local_confirmation": item["activity_id"] in _active_confirmations(state),
        })

    # Recommendations: conservative, evidence-bounded, never infer wear.
    recommendations: list[dict[str, Any]] = []
    if suspect_count:
        suspect_names = [
            (catalog["by_uuid"].get(uuid) or {}).get("label") or uuid
            for uuid in suspect_shoe_uuids
        ]
        recommendations.append({
            "code": "confirm_suspect_defaults",
            "severity": "caution",
            "message": (
                f"近{days}天有{suspect_count}条装备关联落在当前默认跑鞋（{'、'.join(suspect_names)}）上，"
                "疑似未改默认装备；这不代表实际穿着，也不计入确认里程。请逐条确认实际用鞋，"
                "确认后用 confirm 记账；若关联有误可用 replace 更正。"
            ),
            "activity_ids": sorted(suspect_activity_ids, reverse=True),
            "shoe_uuids": suspect_shoe_uuids,
        })
    for rotation in rotation_list:
        if rotation["symptom_notes"]:
            latest = rotation["symptom_notes"][0]
            recommendations.append({
                "code": "symptom_review",
                "severity": "warning",
                "message": (
                    f"{rotation['shoe_name']} 近期有症状/不适记录：「{str(latest.get('text') or '')[:160]}」。"
                    "建议先暂停或谨慎使用该鞋并确认恢复情况；本工具不作诊断，也不把不适归因于鞋或里程。"
                ),
                "shoe_uuid": rotation["shoe_uuid"],
                "shoe_name": rotation["shoe_name"],
                "notes": rotation["symptom_notes"],
            })
        max_km = rotation.get("user_max_distance_km")
        if rotation.get("user_limit_reached") is True:
            recommendations.append({
                "code": "user_distance_limit_reached",
                "severity": "info",
                "message": (
                    f"{rotation['shoe_name']} 已确认累计 {rotation['confirmed_total_distance_km']} km，"
                    f"达到/超过你设置的提醒上限 {max_km} km。仅建议人工检查外底、中底、鞋面与穿着感，"
                    "并自行决定是否继续使用；里程本身不证明鞋已磨损。"
                ),
                "shoe_uuid": rotation["shoe_uuid"],
                "shoe_name": rotation["shoe_name"],
            })
        elif isinstance(max_km, (int, float)) and max_km > 0 and rotation.get("user_limit_used_pct", 0) >= 90:
            recommendations.append({
                "code": "user_distance_limit_near",
                "severity": "info",
                "message": (
                    f"{rotation['shoe_name']} 已确认累计 {rotation['confirmed_total_distance_km']} km，"
                    f"接近你设置的 {max_km} km 提醒上限（{rotation['user_limit_used_pct']}%）。"
                    "可提前人工检查鞋况；不根据里程推断磨损或强制退役。"
                ),
                "shoe_uuid": rotation["shoe_uuid"],
                "shoe_name": rotation["shoe_name"],
            })
    top = rotation_list[0] if rotation_list else None
    if top and top["confirmed_distance_m"] > 0 and top["confirmed_share_of_window_mileage"] is not None:
        if top["confirmed_run_count"] >= 2 and top["confirmed_share_of_window_mileage"] >= 0.85:
            recommendations.append({
                "code": "rotation_concentration",
                "severity": "info",
                "message": (
                    f"近{days}天已确认里程的{round(top['confirmed_share_of_window_mileage'] * 100)}%集中在"
                    f"{top['shoe_name']}（{top['confirmed_run_count']}次，{top['confirmed_distance_km']} km）。"
                    "若当前无不适可按计划继续；如考虑轮换，请先确认其他鞋的鞋况与适配。轮换不是防伤保证。"
                ),
                "shoe_uuid": top["shoe_uuid"],
                "shoe_name": top["shoe_name"],
            })
    if unconfirmed_count:
        recommendations.append({
            "code": "confirm_recent_actual_shoes",
            "severity": "info",
            "message": (
                f"近{days}天窗口内已检查的跑步中有{unconfirmed_count}次没有确认实穿记录；"
                "未确认活动不计入实际里程，也不用默认或网页关联代替确认。"
            ),
            "activity_ids": [
                activity["activity_id"] for activity in activities_out
                if not activity.get("wear_confirmed")
            ],
        })
    if total_confirmed_m_window <= 0:
        recommendations.append({
            "code": "no_confirmed_mileage",
            "severity": "info",
            "message": (
                f"近{days}天本地确认账本没有确认实穿里程；不生成具体鞋款的里程、磨损或轮换结论。"
            ),
        })

    warnings: list[str] = []
    if total_running_in_window > len(selected):
        warnings.append("activity_limit_applied")
    if association_errors:
        warnings.append("some_activity_gear_lookups_failed")
    if skipped_undated:
        warnings.append("some_activities_skipped_without_date")
    if archived and any("resolved_shoe_uuid" not in item or item["resolved_shoe_uuid"] is None for item in archived_out):
        warnings.append("some_archived_evidence_shoe_labels_unmatched")
    if manifest.get("available") and not manifest.get("valid"):
        warnings.append("incremental_manifest_invalid")

    return {
        "status": "ok",
        "window": {
            "days": days,
            "start_date": start_iso,
            "end_date": end_iso,
            "inclusive": True,
            "as_of": end_iso,
        },
        "activity_count": len(activities_out),
        "running_activities_in_window_total": total_running_in_window,
        "confirmed_activity_count": len(activities_out) - unconfirmed_count,
        "unconfirmed_activity_count": unconfirmed_count,
        "confirmed_distance_m_in_window": round(total_confirmed_m_window, 5),
        "confirmed_distance_km_in_window": _km_from_m(total_confirmed_m_window),
        "garmin_associated_distance_km_not_confirmed": round(
            sum(item["garmin_associated_distance_m"] for item in rotation_list) / 1000.0, 5
        ),
        "suspect_default_association_count": suspect_count,
        "suspect_default_activity_ids": sorted(suspect_activity_ids, reverse=True),
        "suspect_default_shoe_uuids": suspect_shoe_uuids,
        "rotation": rotation_list,
        "activities": activities_out,
        "wear_notes": wear_notes,
        "symptom_notes": symptom_notes,
        "general_notes": general_notes,
        "recommendations": recommendations,
        "archived_evidence": archived_out,
        "incremental_manifest": _manifest_public(manifest),
        "incremental_manifest_confirmations": [
            dict(item) for item in manifest.get("confirmations", [])
        ],
        "incremental_manifest_revocations": list(manifest.get("revocations", [])),
        "association_errors": association_errors,
        "warnings": warnings,
        "skipped": {
            "non_running_activities": skipped_non_running,
            "undated_activities": skipped_undated,
        },
        "mileage_basis": "explicit_confirmations_only",
        "wear_inferred": False,
        "policy": (
            "Only explicit confirmations (local, incremental.py manifest, or structured archive) "
            "count as mileage; local events override imported evidence and revocations suppress "
            "imported confirmations for the same activity ID. Only associations to the current "
            "default gear for an activity type (without a matching confirmation) are flagged "
            "as suspect. Non-default associations are never auto-confirmed. Wear is not inferred."
        ),
    }


def _normalize_training_type(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ShoesError("invalid_training_type")
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    if key not in TRAINING_TYPE_SET:
        raise ShoesError("invalid_training_type")
    return key


def _normalize_usage_tags(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ShoesError("invalid_usage_tags")
    output: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ShoesError("invalid_usage_tags")
        key = item.strip().lower().replace("-", "_").replace(" ", "_")
        if key not in TRAINING_TYPE_SET:
            raise ShoesError("invalid_usage_tags")
        if key not in output:
            output.append(key)
    if len(output) > len(TRAINING_TYPES):
        raise ShoesError("invalid_usage_tags")
    return output


def _preference_public(event: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(event, dict) or event.get("cleared") or not event.get("shoe_uuid"):
        return None
    return {
        "training_type": event.get("training_type"),
        "shoe_uuid": event.get("shoe_uuid"),
        "shoe_name": event.get("shoe_name"),
        "source": event.get("source"),
        "evidence_ref": event.get("evidence_ref"),
        "set_at": event.get("recorded_at"),
        "event_id": event.get("event_id"),
    }


def _preferences_payload(state: dict[str, Any]) -> dict[str, Any]:
    prefs = _latest_preferences(state)
    tags_map = _latest_shoe_usage_tags(state)
    preferences = {
        tt: _preference_public(prefs.get(tt)) for tt in TRAINING_TYPES
    }
    shoe_usage_tags = []
    for shoe_uuid, event in tags_map.items():
        tags = event.get("tags") if isinstance(event.get("tags"), list) else []
        if not tags:
            continue
        shoe_usage_tags.append({
            "shoe_uuid": shoe_uuid,
            "shoe_name": event.get("shoe_name"),
            "tags": [tag for tag in tags if tag in TRAINING_TYPE_SET],
            "source": event.get("source"),
            "evidence_ref": event.get("evidence_ref"),
            "set_at": event.get("recorded_at"),
            "event_id": event.get("event_id"),
        })
    shoe_usage_tags.sort(key=lambda item: (str(item.get("shoe_name") or ""), item["shoe_uuid"]))
    return {
        "training_types": list(TRAINING_TYPES),
        "preferences": preferences,
        "shoe_usage_tags": shoe_usage_tags,
    }


def _action_preferences() -> dict[str, Any]:
    state = _load_state()
    return {
        "status": "ok",
        ** _preferences_payload(state),
        "ledger_path": str(_ledger_path()),
        "basis": "explicit_local_preferences_and_usage_tags_only",
        "pace_used": False,
        "wear_inferred": False,
    }


def _suggestion_entry(
    shoe_uuid: str,
    fallback_name: str | None,
    gear: dict[str, Any] | None,
    sources: list[str],
    event: dict[str, Any] | None = None,
) -> dict[str, Any]:
    available = bool(gear is not None and gear.get("is_shoe"))
    active = bool(available and gear.get("status") in (None, "active"))
    return {
        "shoe_uuid": shoe_uuid,
        "shoe_name": gear.get("label") if gear else (fallback_name or shoe_uuid),
        "available_in_catalog": available,
        "is_active_shoe": active,
        "status": gear.get("status") if gear else None,
        "user_max_distance_km": gear.get("max_distance_km") if gear else None,
        "sources": sources,
        "source": event.get("source") if isinstance(event, dict) else None,
        "set_at": event.get("recorded_at") if isinstance(event, dict) else None,
    }


def _action_suggest(client: Any, training_type: Any) -> dict[str, Any]:
    """Suggest shoes only from explicit local preferences/usage tags, never pace."""
    tt = _normalize_training_type(training_type)
    catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    state = _load_state()
    prefs = _latest_preferences(state)
    tags_map = _latest_shoe_usage_tags(state)
    pref_event = prefs.get(tt)
    preference_entry: dict[str, Any] | None = None
    if isinstance(pref_event, dict) and not pref_event.get("cleared") and pref_event.get("shoe_uuid"):
        pref_uuid = pref_event["shoe_uuid"]
        gear = catalog["by_uuid"].get(pref_uuid)
        preference_entry = _suggestion_entry(
            pref_uuid, pref_event.get("shoe_name"), gear, ["explicit_preference"], pref_event
        )
    tagged_entries: list[dict[str, Any]] = []
    for shoe_uuid, event in tags_map.items():
        tags = event.get("tags") if isinstance(event.get("tags"), list) else []
        if tt not in tags:
            continue
        gear = catalog["by_uuid"].get(shoe_uuid)
        tagged_entries.append(_suggestion_entry(
            shoe_uuid, event.get("shoe_name"), gear, ["explicit_usage_tag"], event
        ))
    tagged_entries.sort(
        key=lambda item: (not item["is_active_shoe"], not item["available_in_catalog"], item["shoe_name"], item["shoe_uuid"])
    )
    suggestions: list[dict[str, Any]] = []
    if preference_entry is not None:
        merged_entry = deepcopy_dict(preference_entry)
        for tag_entry in tagged_entries:
            if tag_entry["shoe_uuid"] == merged_entry["shoe_uuid"]:
                if "explicit_usage_tag" not in merged_entry["sources"]:
                    merged_entry["sources"].append("explicit_usage_tag")
            else:
                suggestions.append(tag_entry)
        suggestions.insert(0, merged_entry)
    else:
        suggestions = tagged_entries
    warnings: list[str] = []
    if preference_entry is not None and not preference_entry["is_active_shoe"]:
        warnings.append("preference_shoe_unavailable_or_retired")
    if any(not item["is_active_shoe"] for item in tagged_entries):
        warnings.append("some_tagged_shoes_unavailable_or_retired")
    if preference_entry is None and len(tagged_entries) > 1:
        warnings.append("multiple_tagged_shoes_ambiguous_primary")
    if preference_entry is not None:
        primary = suggestions[0]
    elif len(tagged_entries) == 1:
        primary = suggestions[0]
    else:
        primary = None
    reason = None
    if not suggestions:
        reason = "no_explicit_preference_or_usage_tags_for_training_type"
    elif primary is None:
        reason = "multiple_tagged_shoes_no_explicit_preference"
    return {
        "status": "ok",
        "training_type": tt,
        "basis": "explicit_local_preferences_and_usage_tags_only",
        "suggestions": suggestions,
        "primary_suggestion": primary,
        "explicit_preference": preference_entry,
        "tagged_shoes": tagged_entries,
        "explicit_data_found": bool(suggestions),
        "reason": reason,
        "warnings": warnings,
        "pace_used": False,
        "inferred_from_pace": False,
        "wear_inferred": False,
        "policy": (
            "仅依据本地显式偏好或显式使用标签推荐；不按配速、距离、活动类型、Garmin 默认装备或关联自动猜测。"
        ),
    }


def deepcopy_dict(value: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _prepare_set_preference(
    client: Any,
    training_type: Any,
    gear_uuid: Any,
    gear_name: Any,
    source: Any,
    evidence_ref: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        tt = _normalize_training_type(training_type)
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_preference"
        evidence_text = _clean_text(evidence_ref, "invalid_evidence_ref", max_len=500)
        state = _load_state()
        current_event = _latest_preferences(state).get(tt)
        current_public = _preference_public(current_event)
        selector_given = bool(
            (isinstance(gear_uuid, str) and gear_uuid.strip())
            or (isinstance(gear_name, str) and gear_name.strip())
        )
        if selector_given:
            catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
            shoe = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=True)
            shoe_uuid = shoe["uuid"]
            shoe_name = shoe["label"]
            cleared = False
            would_change = not (
                current_event is not None
                and not current_event.get("cleared")
                and current_event.get("shoe_uuid") == shoe_uuid
            )
            reason = None if would_change else "already_set"
        else:
            shoe_uuid = None
            shoe_name = None
            cleared = True
            would_change = bool(current_public is not None)
            reason = None if would_change else "no_active_preference"
    except ShoesError as exc:
        return _rejected(exc.code), None
    candidate = {
        "training_type": tt,
        "shoe_uuid": shoe_uuid,
        "shoe_name": shoe_name,
        "cleared": cleared,
        "source": source_text,
        "evidence_ref": evidence_text,
    }
    return None, {
        "candidate": candidate,
        "current_preference": current_public,
        "would_change": would_change,
        "reason": reason,
        "state": state,
    }


def _preview_set_preference(
    client: Any,
    training_type: Any,
    gear_uuid: Any,
    gear_name: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_set_preference(
        client, training_type, gear_uuid, gear_name, source, evidence_ref
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    return {
        "status": "preview",
        "action": "set_preference",
        "would_change": internal["would_change"],
        "reason": internal["reason"],
        "training_type": candidate["training_type"],
        "preference": None if candidate["cleared"] else {
            "training_type": candidate["training_type"],
            "shoe_uuid": candidate["shoe_uuid"],
            "shoe_name": candidate["shoe_name"],
            "source": candidate["source"],
            "evidence_ref": candidate["evidence_ref"],
        },
        "clears_preference": candidate["cleared"],
        "current_preference": internal["current_preference"],
        "read_only_preview": True,
        "pace_used": False,
        "wear_inferred": False,
    }


def _apply_set_preference(
    client: Any,
    training_type: Any,
    gear_uuid: Any,
    gear_name: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_set_preference(
        client, training_type, gear_uuid, gear_name, source, evidence_ref
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    if not internal["would_change"]:
        return {
            "status": "unchanged",
            "action": "set_preference",
            "reason": internal["reason"],
            "training_type": candidate["training_type"],
            "preference": internal["current_preference"],
            "clears_preference": candidate["cleared"],
            "readback_verified": True,
            "ledger_path": str(_ledger_path()),
            "pace_used": False,
            "wear_inferred": False,
        }
    state = internal["state"]
    next_id = state["next_event_id"]
    event = {
        "event_id": f"evt-{next_id:06d}",
        "kind": "preference",
        "recorded_at": _now_iso(),
        "training_type": candidate["training_type"],
        "shoe_uuid": candidate["shoe_uuid"],
        "shoe_name": candidate["shoe_name"],
        "cleared": candidate["cleared"],
        "source": candidate["source"],
        "evidence_ref": candidate["evidence_ref"],
    }
    state["events"].append(event)
    state["next_event_id"] = next_id + 1
    state["updated_at"] = event["recorded_at"]
    path = _ledger_path()
    try:
        _write_state(path, state)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="set_preference",
            failed_step="write_local_ledger",
            before={"ledger_path": str(path), "current_preference": internal["current_preference"]},
            after={},
            remaining_steps=[{"op": "append_preference", "event_id": event["event_id"]}],
            error=exc,
        )
    try:
        readback_state = _load_state(path)
        readback_event = _latest_preferences(readback_state).get(candidate["training_type"])
    except Exception as exc:
        return _write_needs_reconciliation(
            action="set_preference",
            failed_step="local_readback",
            before={"ledger_path": str(path)},
            after={"readback_error": "invalid_local_ledger"},
            completed_steps=[{"op": "append_preference", "event_id": event["event_id"]}],
            partial_failure=True,
            error=exc,
        )
    if readback_event is None or readback_event.get("event_id") != event["event_id"]:
        return _write_needs_reconciliation(
            action="set_preference",
            failed_step="verification",
            before={"ledger_path": str(path)},
            after={"observed_event_id": readback_event.get("event_id") if readback_event else None},
            completed_steps=[{"op": "append_preference", "event_id": event["event_id"]}],
            partial_failure=True,
            error_type="local_readback_mismatch",
        )
    public = _preference_public(readback_event)
    return {
        "status": "preference_updated",
        "action": "set_preference",
        "training_type": candidate["training_type"],
        "preference": public,
        "clears_preference": candidate["cleared"],
        "readback_verified": True,
        "ledger_path": str(path),
        "pace_used": False,
        "wear_inferred": False,
    }


def _prepare_usage_tags(
    client: Any,
    gear_uuid: Any,
    gear_name: Any,
    usage_tags: Any,
    source: Any,
    evidence_ref: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        tags = _normalize_usage_tags(usage_tags)
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_usage_tags"
        evidence_text = _clean_text(evidence_ref, "invalid_evidence_ref", max_len=500)
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
        shoe = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=True)
        state = _load_state()
        current_event = _latest_shoe_usage_tags(state).get(shoe["uuid"])
        current_tags = (
            [tag for tag in current_event.get("tags") or [] if tag in TRAINING_TYPE_SET]
            if isinstance(current_event, dict) else []
        )
        would_change = current_tags != tags
    except ShoesError as exc:
        return _rejected(exc.code), None
    candidate = {
        "shoe_uuid": shoe["uuid"],
        "shoe_name": shoe["label"],
        "tags": tags,
        "source": source_text,
        "evidence_ref": evidence_text,
    }
    return None, {
        "candidate": candidate,
        "current_tags": current_tags,
        "would_change": would_change,
        "reason": None if would_change else "tags_unchanged",
        "state": state,
    }


def _preview_usage_tags(
    client: Any,
    gear_uuid: Any,
    gear_name: Any,
    usage_tags: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_usage_tags(
        client, gear_uuid, gear_name, usage_tags, source, evidence_ref
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    return {
        "status": "preview",
        "action": "tag",
        "would_change": internal["would_change"],
        "reason": internal["reason"],
        "shoe": {
            "shoe_uuid": candidate["shoe_uuid"],
            "shoe_name": candidate["shoe_name"],
        },
        "usage_tags": candidate["tags"],
        "current_tags": internal["current_tags"],
        "read_only_preview": True,
        "pace_used": False,
        "wear_inferred": False,
    }


def _apply_usage_tags(
    client: Any,
    gear_uuid: Any,
    gear_name: Any,
    usage_tags: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_usage_tags(
        client, gear_uuid, gear_name, usage_tags, source, evidence_ref
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    if not internal["would_change"]:
        return {
            "status": "unchanged",
            "action": "tag",
            "reason": internal["reason"],
            "shoe": {
                "shoe_uuid": candidate["shoe_uuid"],
                "shoe_name": candidate["shoe_name"],
            },
            "usage_tags": internal["current_tags"],
            "readback_verified": True,
            "ledger_path": str(_ledger_path()),
            "pace_used": False,
            "wear_inferred": False,
        }
    state = internal["state"]
    next_id = state["next_event_id"]
    event = {
        "event_id": f"evt-{next_id:06d}",
        "kind": "usage_tags",
        "recorded_at": _now_iso(),
        "shoe_uuid": candidate["shoe_uuid"],
        "shoe_name": candidate["shoe_name"],
        "tags": list(candidate["tags"]),
        "source": candidate["source"],
        "evidence_ref": candidate["evidence_ref"],
    }
    state["events"].append(event)
    state["next_event_id"] = next_id + 1
    state["updated_at"] = event["recorded_at"]
    path = _ledger_path()
    try:
        _write_state(path, state)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="tag",
            failed_step="write_local_ledger",
            before={"ledger_path": str(path), "current_tags": internal["current_tags"]},
            after={},
            remaining_steps=[{"op": "append_usage_tags", "event_id": event["event_id"]}],
            error=exc,
        )
    try:
        readback_state = _load_state(path)
        readback_event = _latest_shoe_usage_tags(readback_state).get(candidate["shoe_uuid"])
    except Exception as exc:
        return _write_needs_reconciliation(
            action="tag",
            failed_step="local_readback",
            before={"ledger_path": str(path)},
            after={"readback_error": "invalid_local_ledger"},
            completed_steps=[{"op": "append_usage_tags", "event_id": event["event_id"]}],
            partial_failure=True,
            error=exc,
        )
    if (
        readback_event is None
        or readback_event.get("event_id") != event["event_id"]
        or list(readback_event.get("tags") or []) != candidate["tags"]
    ):
        return _write_needs_reconciliation(
            action="tag",
            failed_step="verification",
            before={"ledger_path": str(path)},
            after={
                "observed_event_id": readback_event.get("event_id") if readback_event else None,
                "observed_tags": list(readback_event.get("tags") or []) if readback_event else None,
            },
            completed_steps=[{"op": "append_usage_tags", "event_id": event["event_id"]}],
            partial_failure=True,
            error_type="local_readback_mismatch",
        )
    return {
        "status": "usage_tags_updated",
        "action": "tag",
        "shoe": {
            "shoe_uuid": candidate["shoe_uuid"],
            "shoe_name": candidate["shoe_name"],
        },
        "usage_tags": list(readback_event.get("tags") or []),
        "previous_tags": internal["current_tags"],
        "readback_verified": True,
        "ledger_path": str(path),
        "pace_used": False,
        "wear_inferred": False,
    }


# ---------------------------------------------------------------------------
# Write actions: previews are read-only; applies verify by readback


def _write_needs_reconciliation(
    *,
    action: str,
    failed_step: str,
    before: Any = None,
    after: Any = None,
    completed_steps: list[dict[str, Any]] | None = None,
    remaining_steps: list[dict[str, Any]] | None = None,
    partial_failure: bool = False,
    error: BaseException | None = None,
    error_type: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "needs_reconciliation",
        "action": action,
        "write_attempted": True,
        "failed_step": failed_step,
        "partial_failure": partial_failure,
        "completed_steps": completed_steps or [],
        "remaining_steps": remaining_steps or [],
        "before": before,
        "after": after,
        "auto_retry": False,
        "message": (
            "写入结果不确定；不会自动重试。请先重新读取云端/本地状态核对，再决定是否用新的 operation_id 处理。"
        ),
    }
    if error is not None:
        result["error_type"] = _error_category(error)
        result["exception"] = type(error).__name__
    elif error_type:
        result["error_type"] = error_type
    if extra:
        result.update(extra)
    return result


def _try_readback_activity_gear(
    client: Any,
    activity_id: int,
    catalog: dict[str, Any],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        return _fetch_activity_gear(client, activity_id, catalog), None
    except Exception as exc:
        return None, _error_category(exc)


def _verify_activity_gear(
    after: list[dict[str, Any]],
    *,
    target_uuid: str,
    remove_uuids: set[str],
    protected_before: list[str],
) -> dict[str, Any]:
    after_uuids = {item["uuid"] for item in after if item.get("uuid")}
    target_present = target_uuid in after_uuids
    remaining_removed = sorted(remove_uuids & after_uuids)
    protected_missing = sorted(set(protected_before) - after_uuids)
    return {
        "ok": bool(target_present and not remaining_removed and not protected_missing),
        "target_present": target_present,
        "remaining_old_shoe_uuids": remaining_removed,
        "protected_non_shoe_missing_uuids": protected_missing,
    }


def _prepare_assign(
    client: Any,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (rejected_dict, internal_plan)."""
    try:
        aid = _require_activity_id(activity_id)
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
        target = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=True)
    except ShoesError as exc:
        return _rejected(exc.code), None
    current = _fetch_activity_gear(client, aid, catalog)
    target_uuid = target["uuid"]
    current_shoes = [item for item in current if item["is_shoe"]]
    target_present = any(item["uuid"] == target_uuid for item in current_shoes)
    other_shoes = [item for item in current_shoes if item["uuid"] != target_uuid]
    protected_before = [item["uuid"] for item in current if not item["is_shoe"] and item.get("uuid")]
    base = {
        "activity_id": aid,
        "target": _public_shoe(target),
        "current_gear": [_public_gear_link(item) for item in current],
        "protected_non_shoe": [
            _public_gear_link(item) for item in current if not item["is_shoe"]
        ],
    }
    if target_present:
        plan = {
            "would_change": False,
            "reason": "already_assigned",
            "completed_plan": [],
            "warnings": ["multiple_shoes_associated"] if other_shoes else [],
            **base,
        }
        return None, {"target": target, "catalog": catalog, "plan": plan, "current": current}
    if other_shoes:
        return _rejected(
            "existing_shoe_association",
            message=(
                "Activity already has a different shoe association; use action=replace "
                "to replace shoes while preserving non-shoe gear."
            ),
            activity_id=aid,
            existing_shoe_uuids=[item["uuid"] for item in other_shoes],
            target={"uuid": target_uuid, "label": target["label"]},
        ), None
    plan = {
        "would_change": True,
        "reason": None,
        "completed_plan": [{"op": "add_gear_to_activity", "gear_uuid": target_uuid}],
        "warnings": [],
        **base,
    }
    return None, {
        "target": target,
        "catalog": catalog,
        "plan": plan,
        "current": current,
        "protected_before": protected_before,
    }


def _preview_assign(client: Any, activity_id: Any, gear_uuid: Any, gear_name: Any) -> dict[str, Any]:
    rejected, internal = _prepare_assign(client, activity_id, gear_uuid, gear_name)
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    return {
        "status": "preview",
        "action": "assign",
        "would_change": plan["would_change"],
        "reason": plan["reason"],
        "activity_id": plan["activity_id"],
        "target": plan["target"],
        "current_gear": plan["current_gear"],
        "protected_non_shoe": plan["protected_non_shoe"],
        "planned_operations": plan["completed_plan"],
        "warnings": plan["warnings"],
        "read_only_preview": True,
        "wear_inferred": False,
    }


def _apply_assign(client: Any, activity_id: Any, gear_uuid: Any, gear_name: Any) -> dict[str, Any]:
    rejected, internal = _prepare_assign(client, activity_id, gear_uuid, gear_name)
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    target = internal["target"]
    if not plan["would_change"]:
        return {
            "status": "unchanged",
            "action": "assign",
            "activity_id": plan["activity_id"],
            "reason": plan["reason"],
            "target": plan["target"],
            "current_gear": plan["current_gear"],
            "readback_verified": True,
            "warnings": plan["warnings"],
            "wear_inferred": False,
        }
    aid = plan["activity_id"]
    target_uuid = target["uuid"]
    catalog = internal["catalog"]
    protected_before = internal["protected_before"]
    before_public = plan["current_gear"]
    try:
        client.add_gear_to_activity(target_uuid, aid)
    except Exception as exc:
        after, after_error = _try_readback_activity_gear(client, aid, catalog)
        target_observed = bool(
            after is not None and any(item.get("uuid") == target_uuid for item in after)
        )
        return _write_needs_reconciliation(
            action="assign",
            failed_step="add_gear_to_activity",
            before={"current_gear": before_public, "protected_non_shoe": plan["protected_non_shoe"]},
            after=(
                {"current_gear": [_public_gear_link(item) for item in after]}
                if after is not None else {"readback_error": after_error}
            ),
            remaining_steps=[{"op": "add_gear_to_activity", "gear_uuid": target_uuid}],
            partial_failure=target_observed,
            error=exc,
            extra={
                "activity_id": aid,
                "target": plan["target"],
                "observed_target_present": target_observed,
            },
        )
    after, readback_error = _try_readback_activity_gear(client, aid, catalog)
    if after is None:
        return _write_needs_reconciliation(
            action="assign",
            failed_step="readback",
            before={"current_gear": before_public},
            after={"readback_error": readback_error},
            completed_steps=[{"op": "add_gear_to_activity", "gear_uuid": target_uuid}],
            error_type="readback_failed",
            extra={"activity_id": aid, "target": plan["target"]},
        )
    verification = _verify_activity_gear(
        after,
        target_uuid=target_uuid,
        remove_uuids=set(),
        protected_before=protected_before,
    )
    after_public = [_public_gear_link(item) for item in after]
    if not verification["ok"]:
        return _write_needs_reconciliation(
            action="assign",
            failed_step="verification",
            before={"current_gear": before_public},
            after={"current_gear": after_public, "verification": verification},
            completed_steps=[{"op": "add_gear_to_activity", "gear_uuid": target_uuid}],
            error_type="readback_mismatch",
            extra={"activity_id": aid, "target": plan["target"]},
        )
    return {
        "status": "assigned",
        "action": "assign",
        "activity_id": aid,
        "gear_uuid": target_uuid,
        "target": plan["target"],
        "current_gear": after_public,
        "protected_non_shoe_unchanged": True,
        "readback_verified": True,
        "completed_operations": [{"op": "add_gear_to_activity", "gear_uuid": target_uuid}],
        "wear_confirmed": False,
        "wear_inferred": False,
        "note": "Association updated; this does not confirm actual wear or add local mileage.",
    }


def _prepare_replace(
    client: Any,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        aid = _require_activity_id(activity_id)
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
        target = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=True)
    except ShoesError as exc:
        return _rejected(exc.code), None
    current = _fetch_activity_gear(client, aid, catalog)
    target_uuid = target["uuid"]
    current_shoes = [item for item in current if item["is_shoe"]]
    ambiguous_shoes = [item for item in current_shoes if not item.get("uuid")]
    if ambiguous_shoes:
        return _rejected(
            "ambiguous_existing_shoe_association",
            message=(
                "An existing shoe association has no usable UUID and cannot be safely "
                "replaced; no changes were made."
            ),
            activity_id=aid,
            ambiguous_shoes=[_public_gear_link(item) for item in ambiguous_shoes],
        ), None
    target_present = any(item["uuid"] == target_uuid for item in current_shoes)
    other_shoes: list[str] = []
    for item in current_shoes:
        if item["uuid"] != target_uuid and item["uuid"] not in other_shoes:
            other_shoes.append(item["uuid"])
    protected_before = [item["uuid"] for item in current if not item["is_shoe"] and item.get("uuid")]
    operations: list[dict[str, Any]] = []
    if not target_present:
        operations.append({"op": "add_gear_to_activity", "gear_uuid": target_uuid})
    for old_uuid in other_shoes:
        operations.append({
            "op": "remove_gear_from_activity",
            "gear_uuid": old_uuid,
            "classification": "shoe",
        })
    plan = {
        "would_change": bool(operations),
        "reason": None if operations else "already_assigned",
        "activity_id": aid,
        "target": _public_shoe(target),
        "current_gear": [_public_gear_link(item) for item in current],
        "protected_non_shoe": [
            _public_gear_link(item) for item in current if not item["is_shoe"]
        ],
        "operations": operations,
        "remove_shoe_uuids": other_shoes,
        "add_target": not target_present,
        "warnings": ["multiple_existing_shoes_will_be_replaced"] if len(other_shoes) > 1 else [],
    }
    return None, {
        "target": target,
        "catalog": catalog,
        "plan": plan,
        "current": current,
        "protected_before": protected_before,
    }


def _preview_replace(client: Any, activity_id: Any, gear_uuid: Any, gear_name: Any) -> dict[str, Any]:
    rejected, internal = _prepare_replace(client, activity_id, gear_uuid, gear_name)
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    return {
        "status": "preview",
        "action": "replace",
        "would_change": plan["would_change"],
        "reason": plan["reason"],
        "activity_id": plan["activity_id"],
        "target": plan["target"],
        "current_gear": plan["current_gear"],
        "protected_non_shoe": plan["protected_non_shoe"],
        "planned_operations": plan["operations"],
        "warnings": plan["warnings"],
        "read_only_preview": True,
        "wear_inferred": False,
    }


def _apply_replace(client: Any, activity_id: Any, gear_uuid: Any, gear_name: Any) -> dict[str, Any]:
    rejected, internal = _prepare_replace(client, activity_id, gear_uuid, gear_name)
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    if not plan["would_change"]:
        return {
            "status": "unchanged",
            "action": "replace",
            "activity_id": plan["activity_id"],
            "reason": plan["reason"],
            "target": plan["target"],
            "current_gear": plan["current_gear"],
            "readback_verified": True,
            "wear_inferred": False,
        }
    aid = plan["activity_id"]
    target_uuid = internal["target"]["uuid"]
    catalog = internal["catalog"]
    protected_before = internal["protected_before"]
    before_snapshot = {
        "current_gear": plan["current_gear"],
        "protected_non_shoe": plan["protected_non_shoe"],
    }
    operations = list(plan["operations"])
    completed: list[dict[str, Any]] = []

    def fail(
        failed_step: str,
        *,
        error: BaseException | None = None,
        error_type: str | None = None,
        remaining: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        after, after_error = _try_readback_activity_gear(client, aid, catalog)
        after_payload: dict[str, Any]
        protected_ok = None
        state_changed = False
        if after is not None:
            verification = _verify_activity_gear(
                after,
                target_uuid=target_uuid,
                remove_uuids=set(plan["remove_shoe_uuids"]),
                protected_before=protected_before,
            )
            protected_ok = not verification["protected_non_shoe_missing_uuids"]
            before_uuids = {item["uuid"] for item in plan["current_gear"] if item.get("uuid")}
            after_uuids = {item["uuid"] for item in after if item.get("uuid")}
            state_changed = before_uuids != after_uuids
            after_payload = {
                "current_gear": [_public_gear_link(item) for item in after],
                "verification": verification,
            }
        else:
            after_payload = {"readback_error": after_error}
        return _write_needs_reconciliation(
            action="replace",
            failed_step=failed_step,
            before=before_snapshot,
            after=after_payload,
            completed_steps=completed,
            remaining_steps=remaining if remaining is not None else operations[len(completed):],
            partial_failure=bool(completed) or state_changed,
            error=error,
            error_type=error_type,
            extra={
                "activity_id": aid,
                "target": plan["target"],
                "protected_non_shoe_unchanged": protected_ok,
            },
        )

    for index, operation in enumerate(operations):
        op = operation["op"]
        try:
            if op == "add_gear_to_activity":
                client.add_gear_to_activity(operation["gear_uuid"], aid)
            elif op == "remove_gear_from_activity":
                # Double-check: never call remove for a protected/non-shoe UUID.
                if operation["gear_uuid"] not in plan["remove_shoe_uuids"]:
                    raise RuntimeError("protected_gear_remove_blocked")
                client.remove_gear_from_activity(operation["gear_uuid"], aid)
            else:
                raise RuntimeError("unsupported_plan_operation")
        except Exception as exc:
            return fail(op, error=exc, remaining=operations[index:])
        completed.append({**operation, "ok": True})

    after, readback_error = _try_readback_activity_gear(client, aid, catalog)
    if after is None:
        return _write_needs_reconciliation(
            action="replace",
            failed_step="readback",
            before=before_snapshot,
            after={"readback_error": readback_error},
            completed_steps=completed,
            partial_failure=True,
            error_type="readback_failed",
            extra={"activity_id": aid, "target": plan["target"]},
        )
    verification = _verify_activity_gear(
        after,
        target_uuid=target_uuid,
        remove_uuids=set(plan["remove_shoe_uuids"]),
        protected_before=protected_before,
    )
    after_public = [_public_gear_link(item) for item in after]
    if not verification["ok"]:
        return _write_needs_reconciliation(
            action="replace",
            failed_step="verification",
            before=before_snapshot,
            after={"current_gear": after_public, "verification": verification},
            completed_steps=completed,
            partial_failure=True,
            error_type="readback_mismatch",
            extra={"activity_id": aid, "target": plan["target"]},
        )
    return {
        "status": "replaced",
        "action": "replace",
        "activity_id": aid,
        "gear_uuid": target_uuid,
        "target": plan["target"],
        "current_gear": after_public,
        "removed_shoe_uuids": list(plan["remove_shoe_uuids"]),
        "protected_non_shoe_unchanged": True,
        "readback_verified": True,
        "completed_operations": completed,
        "warnings": plan["warnings"],
        "wear_confirmed": False,
        "wear_inferred": False,
        "note": "Association updated; non-shoe gear was preserved and never removed.",
    }


def _prepare_default(
    client: Any,
    activity_type: Any,
    activity_types: Any,
    gear_uuid: Any,
    gear_name: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        types = _normalize_running_types(activity_type, activity_types)
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
        target = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=True)
    except ShoesError as exc:
        return _rejected(exc.code), None
    target_uuid = target["uuid"]
    per_type: dict[str, dict[str, Any]] = {}
    planned_add: list[str] = []
    planned_remove: dict[str, list[str]] = {}
    for key in types:
        current = list(catalog["defaults_by_activity"].get(key, []))
        current_shoes = [
            uuid for uuid in current
            if uuid in catalog["by_uuid"] and catalog["by_uuid"][uuid]["is_shoe"]
        ]
        other_shoes = [uuid for uuid in current_shoes if uuid != target_uuid]
        protected = [uuid for uuid in current if uuid not in current_shoes]
        needs_add = target_uuid not in current
        if needs_add:
            planned_add.append(key)
        if other_shoes:
            planned_remove[key] = other_shoes
        per_type[key] = {
            "current_default_shoe_uuids": current_shoes,
            "current_protected_default_uuids": protected,
            "add_target": needs_add,
            "remove_other_shoe_uuids": other_shoes,
        }
    would_change = bool(planned_add or planned_remove)
    plan = {
        "activity_types": types,
        "target": _public_shoe(target),
        "per_type": per_type,
        "planned_add": planned_add,
        "planned_remove_other_shoe_defaults": planned_remove,
        "would_change": would_change,
        "reason": None if would_change else "already_default",
    }
    return None, {
        "target": target,
        "catalog": catalog,
        "plan": plan,
        "profile_id": catalog["profile_id"],
        "protected_before": {key: per_type[key]["current_protected_default_uuids"] for key in types},
    }


def _preview_default(
    client: Any,
    activity_type: Any,
    activity_types: Any,
    gear_uuid: Any,
    gear_name: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_default(
        client, activity_type, activity_types, gear_uuid, gear_name
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    return {
        "status": "preview",
        "action": "default",
        "would_change": plan["would_change"],
        "reason": plan["reason"],
        "activity_types": plan["activity_types"],
        "target": plan["target"],
        "planned_add": plan["planned_add"],
        "planned_remove_other_shoe_defaults": plan["planned_remove_other_shoe_defaults"],
        "current_by_activity_type": {
            key: {
                "shoe_default_uuids": values["current_default_shoe_uuids"],
                "protected_other_default_uuids": values["current_protected_default_uuids"],
            }
            for key, values in plan["per_type"].items()
        },
        "read_only_preview": True,
        "wear_inferred": False,
    }


def _defaults_public(
    catalog: dict[str, Any],
    types: list[str],
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for key in types:
        uuids = catalog["defaults_by_activity"].get(key, [])
        result[key] = [
            {
                "uuid": uuid,
                "label": (catalog["by_uuid"].get(uuid) or {}).get("label") or uuid,
                "is_shoe": bool((catalog["by_uuid"].get(uuid) or {}).get("is_shoe")),
                "in_catalog": uuid in catalog["by_uuid"],
            }
            for uuid in uuids
        ]
    return result


def _apply_default(
    client: Any,
    activity_type: Any,
    activity_types: Any,
    gear_uuid: Any,
    gear_name: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_default(
        client, activity_type, activity_types, gear_uuid, gear_name
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    plan = internal["plan"]
    if not plan["would_change"]:
        return {
            "status": "unchanged",
            "action": "default",
            "reason": plan["reason"],
            "activity_types": plan["activity_types"],
            "target": plan["target"],
            "defaults": _defaults_public(internal["catalog"], plan["activity_types"]),
            "readback_verified": True,
            "wear_inferred": False,
        }
    types = plan["activity_types"]
    target_uuid = internal["target"]["uuid"]
    catalog = internal["catalog"]
    profile_id = internal["profile_id"]
    protected_before = internal["protected_before"]
    before = {
        "defaults": _defaults_public(catalog, types),
        "protected_non_shoe_defaults": protected_before,
    }
    completed: list[dict[str, Any]] = []
    remaining_initial = [
        {"op": "set_default_true", "activity_type": key, "gear_uuid": target_uuid}
        for key in plan["planned_add"]
    ]

    def fail(
        failed_step: str,
        *,
        error: BaseException | None = None,
        error_type: str | None = None,
        remaining: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        after_payload: dict[str, Any]
        try:
            after_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
            after_payload = {"defaults": _defaults_public(after_catalog, types)}
            after_catalog_ok = True
        except Exception as read_exc:
            after_payload = {"readback_error": _error_category(read_exc)}
            after_catalog_ok = False
        protected_unchanged = None
        if after_catalog_ok:
            protected_unchanged = all(
                set(protected_before[key]).issubset(
                    set(after_catalog["defaults_by_activity"].get(key, []))
                )
                for key in types
            )
        return _write_needs_reconciliation(
            action="default",
            failed_step=failed_step,
            before=before,
            after=after_payload,
            completed_steps=completed,
            remaining_steps=remaining if remaining is not None else [],
            partial_failure=bool(completed),
            error=error,
            error_type=error_type,
            extra={
                "activity_types": types,
                "target": plan["target"],
                "protected_non_shoe_defaults_unchanged": protected_unchanged,
            },
        )

    for key in plan["planned_add"]:
        try:
            client.set_gear_default(key.upper(), target_uuid, defaultGear=True)
        except Exception as exc:
            return fail(
                "set_gear_default_true",
                error=exc,
                remaining=[{"op": "set_default_true", "activity_type": key, "gear_uuid": target_uuid}],
            )
        completed.append({"op": "set_default_true", "activity_type": key, "gear_uuid": target_uuid})

    # Read back before deciding whether old defaults still need explicit removal.
    try:
        after_add_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    except Exception as exc:
        return fail("readback_after_add", error=exc)
    removal_todo: list[tuple[str, str]] = []
    current_after_add = after_add_catalog["defaults_by_activity"]
    for key in types:
        for old_uuid in plan["planned_remove_other_shoe_defaults"].get(key, []):
            if old_uuid in current_after_add.get(key, []):
                # Only remove shoes known to be shoes; unknown/non-shoe defaults stay protected.
                old_item = after_add_catalog["by_uuid"].get(old_uuid)
                if old_item and old_item["is_shoe"] and old_uuid != target_uuid:
                    removal_todo.append((key, old_uuid))
    for index, (key, old_uuid) in enumerate(removal_todo):
        try:
            client.set_gear_default(key.upper(), old_uuid, defaultGear=False)
        except Exception as exc:
            return fail(
                "set_gear_default_false",
                error=exc,
                remaining=[
                    {"op": "set_default_false", "activity_type": k, "gear_uuid": u}
                    for k, u in removal_todo[index:]
                ],
            )
        completed.append({"op": "set_default_false", "activity_type": key, "gear_uuid": old_uuid})

    try:
        final_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    except Exception as exc:
        return fail("final_readback", error=exc)
    final_defaults = final_catalog["defaults_by_activity"]
    problems: list[str] = []
    for key in types:
        current = final_defaults.get(key, [])
        if target_uuid not in current:
            problems.append(f"target_missing:{key}")
        other_remaining = [
            uuid for uuid in current
            if uuid != target_uuid and uuid in final_catalog["by_uuid"]
            and final_catalog["by_uuid"][uuid]["is_shoe"]
        ]
        if other_remaining:
            problems.append(f"other_shoe_default_remaining:{key}")
        missing_protected = sorted(set(protected_before[key]) - set(current))
        if missing_protected:
            problems.append(f"protected_default_missing:{key}")
    final_public = _defaults_public(final_catalog, types)
    if problems:
        return _write_needs_reconciliation(
            action="default",
            failed_step="verification",
            before=before,
            after={"defaults": final_public, "problems": problems},
            completed_steps=completed,
            partial_failure=True,
            error_type="readback_mismatch",
            extra={
                "activity_types": types,
                "target": plan["target"],
                "protected_non_shoe_defaults_unchanged": not any(
                    p.startswith("protected_default_missing") for p in problems
                ),
            },
        )
    return {
        "status": "default_updated",
        "action": "default",
        "activity_types": types,
        "target": plan["target"],
        "defaults": final_public,
        "removed_other_shoe_defaults": [
            {"activity_type": item["activity_type"], "gear_uuid": item["gear_uuid"]}
            for item in completed if item["op"] == "set_default_false"
        ],
        "protected_non_shoe_defaults_unchanged": True,
        "readback_verified": True,
        "completed_operations": completed,
        "wear_confirmed": False,
        "wear_inferred": False,
        "note": "Default gear updated; defaults are convenience associations, not confirmed wear.",
    }


def _validate_create_fields(
    brand: Any,
    model: Any,
    name: Any,
    first_use_date: Any,
    max_usage_distance_km: Any,
    notes: Any,
    activity_types: Any,
) -> dict[str, Any]:
    brand_text = _clean_text(brand, "invalid_brand", required=True, max_len=120)
    model_text = _clean_text(model, "invalid_model", required=True, max_len=120)
    name_text = _clean_text(name, "invalid_name", required=True, max_len=120)
    date_text = _parse_iso_date(first_use_date, "invalid_first_use_date")
    max_km = _opt_positive_float(max_usage_distance_km, "invalid_max_usage_distance_km", 100000.0)
    notes_text = _clean_text(notes, "invalid_notes", max_len=2000)
    keys = None
    if activity_types is not None:
        if not isinstance(activity_types, list):
            raise ShoesError("activity_types_must_be_list")
        keys = _normalize_running_types("running", activity_types) if activity_types else None
    return {
        "gear_type": "SHOES",
        "brand": brand_text,
        "model": model_text,
        "name": name_text,
        "first_use_date": date_text,
        "usage_type": "DISTANCE",
        "max_usage_distance_km": max_km,
        "notes": notes_text,
        "activity_type_keys": keys,
    }


def _duplicate_active_shoe(catalog: dict[str, Any], name: str) -> dict[str, Any] | None:
    folded = " ".join(name.casefold().split())
    compact = _compact_label(name)
    for shoe in catalog["shoes"]:
        if shoe.get("status") not in (None, "active"):
            continue
        labels = [label for label in (shoe.get("name"), shoe.get("full_name")) if isinstance(label, str)]
        if any(
            " ".join(label.casefold().split()) == folded
            or (compact and _compact_label(label) == compact)
            for label in labels
        ):
            return shoe
    return None


def _create_payload(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "gear_type": spec["gear_type"],
        "brand": spec["brand"],
        "model": spec["model"],
        "name": spec["name"],
        "first_use_date": spec["first_use_date"],
        "usage_type": spec["usage_type"],
        "max_usage_distance_km": spec["max_usage_distance_km"],
        "notes": spec["notes"],
        "activity_type_keys": spec["activity_type_keys"],
    }


def _extract_created_uuid(response: Any) -> str | None:
    if isinstance(response, dict):
        for key in ("uuid", "gearUUID", "gearUuid", "gear_uuid"):
            candidate = _normalize_uuid(response.get(key))
            if candidate:
                return candidate
        nested = response.get("gear")
        if isinstance(nested, dict):
            return _extract_created_uuid(nested)
    return None


def _preview_create(
    client: Any,
    brand: Any,
    model: Any,
    name: Any,
    first_use_date: Any,
    max_usage_distance_km: Any,
    notes: Any,
    activity_types: Any,
) -> dict[str, Any]:
    try:
        spec = _validate_create_fields(
            brand, model, name, first_use_date, max_usage_distance_km, notes, activity_types
        )
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    except ShoesError as exc:
        return _rejected(exc.code)
    duplicate = _duplicate_active_shoe(catalog, spec["name"])
    if duplicate is not None:
        return _rejected(
            "duplicate_active_shoe_name",
            existing_uuid=duplicate["uuid"],
            existing_label=duplicate["label"],
        )
    return {
        "status": "preview",
        "action": "create",
        "would_change": True,
        "would_create": _create_payload(spec),
        "read_only_preview": True,
        "wear_inferred": False,
    }


def _apply_create(
    client: Any,
    brand: Any,
    model: Any,
    name: Any,
    first_use_date: Any,
    max_usage_distance_km: Any,
    notes: Any,
    activity_types: Any,
) -> dict[str, Any]:
    try:
        spec = _validate_create_fields(
            brand, model, name, first_use_date, max_usage_distance_km, notes, activity_types
        )
        before_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    except ShoesError as exc:
        return _rejected(exc.code)
    duplicate = _duplicate_active_shoe(before_catalog, spec["name"])
    if duplicate is not None:
        return _rejected(
            "duplicate_active_shoe_name",
            existing_uuid=duplicate["uuid"],
            existing_label=duplicate["label"],
        )
    before_uuids = set(before_catalog["by_uuid"])
    payload = _create_payload(spec)
    try:
        response = client.create_gear(
            gear_type=payload["gear_type"],
            brand=payload["brand"],
            model=payload["model"],
            name=payload["name"],
            first_use_date=payload["first_use_date"],
            usage_type=payload["usage_type"],
            max_usage_distance_km=payload["max_usage_distance_km"],
            notes=payload["notes"],
            activity_type_keys=payload["activity_type_keys"],
        )
    except Exception as exc:
        observed_candidates: list[dict[str, Any]] = []
        try:
            after_error_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
            observed_candidates = [
                _public_gear(item) for item in after_error_catalog["shoes"]
                if item["uuid"] not in before_uuids
            ]
        except Exception:
            pass
        return _write_needs_reconciliation(
            action="create",
            failed_step="create_gear",
            before={"gear_count": len(before_catalog["gear"]), "requested": payload},
            after={"new_shoes_observed": observed_candidates},
            remaining_steps=[{"op": "create_gear", "requested": payload}],
            error=exc,
            extra={"observed_candidates": observed_candidates},
        )
    response_uuid = _extract_created_uuid(response)
    try:
        after_catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="create",
            failed_step="readback",
            before={"gear_count": len(before_catalog["gear"]), "requested": payload},
            after={"response_uuid": response_uuid},
            completed_steps=[{"op": "create_gear", "response_uuid": response_uuid}],
            error=exc,
            extra={"created_uuid_from_response": response_uuid},
        )
    new_items = [item for item in after_catalog["shoes"] if item["uuid"] not in before_uuids]
    created_uuid = response_uuid
    if created_uuid is None:
        # Fallback: accept only a single new shoe with the requested display name.
        if len(new_items) == 1:
            created_uuid = new_items[0]["uuid"]
        else:
            return _write_needs_reconciliation(
                action="create",
                failed_step="verification",
                before={"gear_count": len(before_catalog["gear"]), "requested": payload},
                after={"new_shoes_observed": [_public_gear(item) for item in new_items]},
                completed_steps=[{"op": "create_gear"}],
                error_type="ambiguous_created_gear_identity",
                extra={"new_shoes_observed": [_public_gear(item) for item in new_items]},
            )
    found = after_catalog["by_uuid"].get(created_uuid)
    problems: list[str] = []
    if found is None:
        problems.append("created_uuid_not_found_in_readback")
    else:
        if not found["is_shoe"]:
            problems.append("created_gear_not_type_shoes")
        if not found.get("name") or " ".join(found["name"].casefold().split()) != " ".join(spec["name"].casefold().split()):
            problems.append("created_name_mismatch")
        if found.get("status") not in (None, "active"):
            problems.append("created_gear_not_active")
        if spec["max_usage_distance_km"] is not None and found.get("max_distance_km") is not None:
            if abs(found["max_distance_km"] - spec["max_usage_distance_km"]) > 0.01:
                problems.append("max_distance_mismatch")
    warnings: list[str] = []
    if found is not None and spec["max_usage_distance_km"] is not None and found.get("max_distance_km") is None:
        warnings.append("max_distance_not_returned_in_readback")
    defaults_verified: bool | None = None
    if spec["activity_type_keys"]:
        try:
            defaults_after = after_catalog["defaults_by_activity"]
        except Exception:
            defaults_after = {}
        missing_defaults = [
            key for key in spec["activity_type_keys"]
            if created_uuid not in defaults_after.get(key, [])
        ]
        defaults_verified = not missing_defaults
        if missing_defaults:
            problems.append("default_association_not_verified")
            warnings.append("missing_default_associations:" + ",".join(missing_defaults))
    if problems:
        return _write_needs_reconciliation(
            action="create",
            failed_step="verification",
            before={"gear_count": len(before_catalog["gear"]), "requested": payload},
            after={
                "created_uuid": created_uuid,
                "observed_gear": _public_gear(found) if found else None,
                "problems": problems,
                "defaults_verified": defaults_verified,
            },
            completed_steps=[{"op": "create_gear", "gear_uuid": created_uuid}],
            partial_failure=True,
            error_type="readback_mismatch",
            extra={"gear_uuid": created_uuid, "problems": problems},
        )
    return {
        "status": "created",
        "action": "create",
        "gear_uuid": created_uuid,
        "gear": _public_gear(found),
        "readback_verified": True,
        "default_associations_verified": defaults_verified,
        "warnings": warnings,
        "completed_operations": [{"op": "create_gear", "gear_uuid": created_uuid}],
        "wear_inferred": False,
    }


def _prepare_confirmation(
    client: Any,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    distance_m: Any,
    symptoms: Any,
    wear_notes: Any,
    source: Any,
    evidence_ref: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        aid = _require_activity_id(activity_id)
        override_distance = _opt_positive_float(distance_m, "invalid_distance_m", 1e8)
        symptom_list = _normalize_symptoms(symptoms)
        wear_text = _clean_text(wear_notes, "invalid_wear_notes", max_len=2000)
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_confirmation"
        evidence_text = _clean_text(evidence_ref, "invalid_evidence_ref", max_len=500)
        catalog = _fetch_catalog(client, include_stats=False, include_notes=False)
        shoe = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=False)
        activity = _fetch_activity(client, aid)
    except ShoesError as exc:
        return _rejected(exc.code), None
    summary_distance = activity.get("distance_m")
    if override_distance is not None:
        used_distance = override_distance
        distance_basis = "explicit_override"
    else:
        if not isinstance(summary_distance, (int, float)) or isinstance(summary_distance, bool) or summary_distance <= 0:
            return _rejected(
                "activity_distance_unavailable",
                message="Activity summary has no positive distance; supply explicit distance_m with evidence.",
            ), None
        used_distance = float(summary_distance)
        distance_basis = "activity_summary"
    candidate = {
        "activity_id": aid,
        "activity_date": activity.get("date"),
        "activity_name": activity.get("name"),
        "shoe_uuid": shoe["uuid"],
        "shoe_name": shoe["label"],
        "distance_m": round(used_distance, 5),
        "distance_km": _km_from_m(used_distance),
        "activity_distance_m": (
            round(float(summary_distance), 5)
            if isinstance(summary_distance, (int, float)) and not isinstance(summary_distance, bool)
            else None
        ),
        "distance_basis": distance_basis,
        "symptoms": symptom_list,
        "wear_notes": wear_text,
        "source": source_text,
        "evidence_ref": evidence_text,
    }
    state = _load_state()
    active = _active_confirmations(state).get(aid)
    if active is not None:
        existing = _normalize_event_public(active)
        same = (
            existing["shoe_uuid"] == candidate["shoe_uuid"]
            and abs(float(existing.get("distance_m") or 0.0) - candidate["distance_m"]) < 1e-6
            and existing.get("source") == candidate["source"]
            and (existing.get("evidence_ref") or "") == candidate["evidence_ref"]
            and existing.get("symptoms") == candidate["symptoms"]
            and (existing.get("wear_notes") or "") == candidate["wear_notes"]
        )
        candidate["existing_confirmation"] = existing
        candidate["would_replace_existing"] = not same
        candidate["already_confirmed_identically"] = same
    else:
        candidate["would_replace_existing"] = False
        candidate["already_confirmed_identically"] = False
    return None, {
        "candidate": candidate,
        "state": state,
        "existing": _normalize_event_public(active) if active is not None else None,
    }


def _preview_confirm(
    client: Any,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    distance_m: Any,
    symptoms: Any,
    wear_notes: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_confirmation(
        client, activity_id, gear_uuid, gear_name, distance_m, symptoms, wear_notes,
        source, evidence_ref,
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    return {
        "status": "preview",
        "action": "confirm",
        "would_change": not candidate["already_confirmed_identically"],
        "reason": "already_confirmed_identically" if candidate["already_confirmed_identically"] else None,
        "confirmation": candidate,
        "existing_confirmation": internal["existing"],
        "replaces_existing": candidate["would_replace_existing"],
        "read_only_preview": True,
        "ledger_path": str(_ledger_path()),
        "wear_inferred": False,
    }


def _apply_confirm(
    client: Any,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    distance_m: Any,
    symptoms: Any,
    wear_notes: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_confirmation(
        client, activity_id, gear_uuid, gear_name, distance_m, symptoms, wear_notes,
        source, evidence_ref,
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    candidate = internal["candidate"]
    if candidate["already_confirmed_identically"]:
        state = internal["state"]
        return {
            "status": "unchanged",
            "action": "confirm",
            "reason": "already_confirmed_identically",
            "confirmation": internal["existing"],
            "readback_verified": True,
            "ledger_path": str(_ledger_path()),
            "wear_inferred": False,
        }
    state = internal["state"]
    active = _active_confirmations(state)
    previous = active.get(candidate["activity_id"])
    next_id = state["next_event_id"]
    event = {
        "event_id": f"evt-{next_id:06d}",
        "kind": "confirmation",
        "recorded_at": _now_iso(),
        "activity_id": candidate["activity_id"],
        "activity_date": candidate["activity_date"],
        "activity_name": candidate["activity_name"],
        "shoe_uuid": candidate["shoe_uuid"],
        "shoe_name": candidate["shoe_name"],
        "distance_m": candidate["distance_m"],
        "distance_km": candidate["distance_km"],
        "activity_distance_m": candidate["activity_distance_m"],
        "distance_basis": candidate["distance_basis"],
        "source": candidate["source"],
        "evidence_ref": candidate["evidence_ref"],
        "symptoms": candidate["symptoms"],
        "wear_notes": candidate["wear_notes"],
        "replaces_event_id": previous.get("event_id") if previous is not None else None,
    }
    state["events"].append(event)
    state["next_event_id"] = next_id + 1
    state["updated_at"] = event["recorded_at"]
    path = _ledger_path()
    try:
        _write_state(path, state)
    except Exception as exc:
        try:
            readback = _load_state(path)
            observed = _active_confirmations(readback).get(candidate["activity_id"])
        except Exception:
            observed = None
        return _write_needs_reconciliation(
            action="confirm",
            failed_step="write_local_ledger",
            before={"ledger_path": str(path), "previous_event_id": event["replaces_event_id"]},
            after={"active_event_id": observed.get("event_id") if observed else None},
            remaining_steps=[{"op": "append_confirmation", "event_id": event["event_id"]}],
            error=exc,
        )
    try:
        readback_state = _load_state(path)
        readback_active = _active_confirmations(readback_state).get(candidate["activity_id"])
    except Exception as exc:
        return _write_needs_reconciliation(
            action="confirm",
            failed_step="local_readback",
            before={"ledger_path": str(path)},
            after={"readback_error": "invalid_local_ledger"},
            completed_steps=[{"op": "append_confirmation", "event_id": event["event_id"]}],
            partial_failure=True,
            error=exc,
        )
    if readback_active is None or readback_active.get("event_id") != event["event_id"]:
        return _write_needs_reconciliation(
            action="confirm",
            failed_step="verification",
            before={"ledger_path": str(path)},
            after={"active_event_id": readback_active.get("event_id") if readback_active else None},
            completed_steps=[{"op": "append_confirmation", "event_id": event["event_id"]}],
            partial_failure=True,
            error_type="local_readback_mismatch",
        )
    public = _normalize_event_public(readback_active)
    totals = _local_totals_for_shoe(readback_state, candidate["shoe_uuid"])
    return {
        "status": "confirmed",
        "action": "confirm",
        "confirmation": public,
        "replaced_previous_event_id": event["replaces_event_id"],
        "local_confirmed_total_for_shoe": totals,
        "readback_verified": True,
        "ledger_path": str(path),
        "mileage_basis": "explicit_user_confirmation_only",
        "wear_inferred": False,
    }


def _preview_revoke(activity_id: Any, reason: Any, source: Any) -> dict[str, Any]:
    try:
        aid = _require_activity_id(activity_id)
        reason_text = _clean_text(reason, "invalid_reason", max_len=1000) or "user_revoked"
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_revocation"
        state = _load_state()
    except ShoesError as exc:
        return _rejected(exc.code)
    active = _active_confirmations(state).get(aid)
    if active is None:
        return _rejected("no_active_confirmation", activity_id=aid)
    return {
        "status": "preview",
        "action": "revoke",
        "would_change": True,
        "activity_id": aid,
        "revoked_confirmation": _normalize_event_public(active),
        "reason": reason_text,
        "source": source_text,
        "read_only_preview": True,
        "ledger_path": str(_ledger_path()),
        "wear_inferred": False,
    }


def _apply_revoke(activity_id: Any, reason: Any, source: Any) -> dict[str, Any]:
    try:
        aid = _require_activity_id(activity_id)
        reason_text = _clean_text(reason, "invalid_reason", max_len=1000) or "user_revoked"
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_revocation"
        state = _load_state()
    except ShoesError as exc:
        return _rejected(exc.code)
    active = _active_confirmations(state).get(aid)
    if active is None:
        return _rejected("no_active_confirmation", activity_id=aid)
    next_id = state["next_event_id"]
    event = {
        "event_id": f"evt-{next_id:06d}",
        "kind": "revocation",
        "recorded_at": _now_iso(),
        "activity_id": aid,
        "reason": reason_text,
        "source": source_text,
        "revokes_event_id": active.get("event_id"),
    }
    state["events"].append(event)
    state["next_event_id"] = next_id + 1
    state["updated_at"] = event["recorded_at"]
    path = _ledger_path()
    try:
        _write_state(path, state)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="revoke",
            failed_step="write_local_ledger",
            before={"ledger_path": str(path), "active_event_id": active.get("event_id")},
            after={},
            remaining_steps=[{"op": "append_revocation", "event_id": event["event_id"]}],
            error=exc,
        )
    try:
        readback_state = _load_state(path)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="revoke",
            failed_step="local_readback",
            before={"ledger_path": str(path)},
            after={"readback_error": "invalid_local_ledger"},
            completed_steps=[{"op": "append_revocation", "event_id": event["event_id"]}],
            partial_failure=True,
            error=exc,
        )
    if aid in _active_confirmations(readback_state):
        return _write_needs_reconciliation(
            action="revoke",
            failed_step="verification",
            before={"ledger_path": str(path), "active_event_id": active.get("event_id")},
            after={"activity_still_active": True},
            completed_steps=[{"op": "append_revocation", "event_id": event["event_id"]}],
            partial_failure=True,
            error_type="local_readback_mismatch",
        )
    return {
        "status": "revoked",
        "action": "revoke",
        "activity_id": aid,
        "revoked_event_id": active.get("event_id"),
        "revocation_event_id": event["event_id"],
        "readback_verified": True,
        "ledger_path": str(path),
    }


def _prepare_note(
    get_client: Callable[[], Any],
    *,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    note_type: Any,
    text: Any,
    source: Any,
    evidence_ref: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        ntype = _normalize_note_type(note_type)
        text_value = _clean_text(text, "invalid_note_text", required=True, max_len=4000)
        source_text = _clean_text(source, "invalid_source", max_len=200) or "user_explicit_note"
        evidence_text = _clean_text(evidence_ref, "invalid_evidence_ref", max_len=500)
        aid = None
        if activity_id not in (None, 0, ""):
            aid = _require_activity_id(activity_id)
        state = _load_state()
        active = _active_confirmations(state)
        selector_given = bool(
            (isinstance(gear_uuid, str) and gear_uuid.strip())
            or (isinstance(gear_name, str) and gear_name.strip())
        )
        shoe_uuid: str | None = None
        shoe_name: str | None = None
        if selector_given:
            catalog = _fetch_catalog(get_client(), include_stats=False, include_notes=False)
            shoe = _resolve_shoe(catalog, gear_uuid, gear_name, require_active=False)
            shoe_uuid, shoe_name = shoe["uuid"], shoe["label"]
            if aid is not None and aid in active and active[aid].get("shoe_uuid") != shoe_uuid:
                return _rejected(
                    "note_shoe_does_not_match_confirmation",
                    activity_id=aid,
                    confirmed_shoe_uuid=active[aid].get("shoe_uuid"),
                ), None
        elif aid is not None and aid in active:
            shoe_uuid = active[aid].get("shoe_uuid")
            shoe_name = active[aid].get("shoe_name")
        else:
            return _rejected("shoe_identifier_required_or_confirmed_activity"), None
    except ShoesError as exc:
        return _rejected(exc.code), None
    note_date = _now().date().isoformat()
    if aid is not None and aid in active:
        confirmation_day = active[aid].get("activity_date")
        if isinstance(confirmation_day, str) and confirmation_day:
            note_date = confirmation_day
    candidate = {
        "event_id": f"evt-{state['next_event_id']:06d}",
        "kind": "note",
        "recorded_at": _now_iso(),
        "note_type": ntype,
        "text": text_value,
        "shoe_uuid": shoe_uuid,
        "shoe_name": shoe_name or "unknown",
        "activity_id": aid,
        "note_date": note_date,
        "source": source_text,
        "evidence_ref": evidence_text,
    }
    return None, {"note": candidate, "state": state}


def _preview_note(
    get_client: Callable[[], Any],
    *,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    note_type: Any,
    text: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_note(
        get_client, activity_id=activity_id, gear_uuid=gear_uuid, gear_name=gear_name,
        note_type=note_type, text=text, source=source, evidence_ref=evidence_ref,
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    return {
        "status": "preview",
        "action": "note",
        "would_change": True,
        "note": internal["note"],
        "read_only_preview": True,
        "ledger_path": str(_ledger_path()),
        "wear_inferred": False,
    }


def _apply_note(
    get_client: Callable[[], Any],
    *,
    activity_id: Any,
    gear_uuid: Any,
    gear_name: Any,
    note_type: Any,
    text: Any,
    source: Any,
    evidence_ref: Any,
) -> dict[str, Any]:
    rejected, internal = _prepare_note(
        get_client, activity_id=activity_id, gear_uuid=gear_uuid, gear_name=gear_name,
        note_type=note_type, text=text, source=source, evidence_ref=evidence_ref,
    )
    if rejected is not None:
        return rejected
    assert internal is not None
    state = internal["state"]
    event = internal["note"]
    next_id = state["next_event_id"]
    event["event_id"] = f"evt-{next_id:06d}"
    state["events"].append(event)
    state["next_event_id"] = next_id + 1
    state["updated_at"] = event["recorded_at"]
    path = _ledger_path()
    try:
        _write_state(path, state)
    except Exception as exc:
        return _write_needs_reconciliation(
            action="note",
            failed_step="write_local_ledger",
            before={"ledger_path": str(path)},
            after={},
            remaining_steps=[{"op": "append_note", "event_id": event["event_id"]}],
            error=exc,
        )
    try:
        readback_state = _load_state(path)
        readback = next(
            (item for item in readback_state["events"] if item.get("event_id") == event["event_id"]),
            None,
        )
    except Exception as exc:
        return _write_needs_reconciliation(
            action="note",
            failed_step="local_readback",
            before={"ledger_path": str(path)},
            after={"readback_error": "invalid_local_ledger"},
            completed_steps=[{"op": "append_note", "event_id": event["event_id"]}],
            partial_failure=True,
            error=exc,
        )
    if readback is None:
        return _write_needs_reconciliation(
            action="note",
            failed_step="verification",
            before={"ledger_path": str(path)},
            after={"note_found": False},
            completed_steps=[{"op": "append_note", "event_id": event["event_id"]}],
            partial_failure=True,
            error_type="local_readback_mismatch",
        )
    return {
        "status": "noted",
        "action": "note",
        "note": {
            "event_id": readback.get("event_id"),
            "note_type": readback.get("note_type"),
            "text": readback.get("text"),
            "shoe_uuid": readback.get("shoe_uuid"),
            "shoe_name": readback.get("shoe_name"),
            "activity_id": readback.get("activity_id"),
            "note_date": readback.get("note_date"),
            "source": readback.get("source"),
            "evidence_ref": readback.get("evidence_ref"),
            "recorded_at": readback.get("recorded_at"),
        },
        "readback_verified": True,
        "ledger_path": str(path),
        "wear_inferred": False,
    }


# ---------------------------------------------------------------------------
# Dispatch and MCP registration


_ACTION_ALIASES = {
    "list": "list",
    "inspect": "inspect_activity",
    "inspect_activity": "inspect_activity",
    "activity": "inspect_activity",
    "activity_inspect": "inspect_activity",
    "assign": "assign",
    "replace": "replace",
    "default": "default",
    "set_default": "default",
    "create": "create",
    "history": "history",
    "ledger": "ledger",
    "confirm": "confirm",
    "revoke": "revoke",
    "unconfirm": "revoke",
    "note": "note",
    "recent": "recent",
    "recent_rotation": "recent",
    "rotation": "recent",
    "suggest": "suggest",
    "recommend_shoe": "suggest",
    "shoe_suggestion": "suggest",
    "preferences": "preferences",
    "list_preferences": "preferences",
    "set_preference": "set_preference",
    "prefer": "set_preference",
    "tag": "tag",
    "set_tags": "tag",
    "set_usage_tags": "tag",
}
READ_ACTIONS = frozenset({
    "list", "inspect_activity", "ledger", "history", "recent", "suggest", "preferences",
})
WRITE_ACTIONS = frozenset({
    "assign", "replace", "default", "create", "confirm", "revoke", "note",
    "set_preference", "tag",
})


def _canonical_action(action: Any) -> str:
    if not isinstance(action, str) or not action.strip():
        raise ShoesError("unsupported_action")
    key = action.strip().lower().replace("-", "_")
    canonical = _ACTION_ALIASES.get(key)
    if canonical is None:
        raise ShoesError("unsupported_action")
    return canonical


def _request_params(action: str, values: dict[str, Any]) -> dict[str, Any]:
    keys_by_action = {
        "assign": ("activity_id", "gear_uuid", "gear_name"),
        "replace": ("activity_id", "gear_uuid", "gear_name"),
        "default": ("gear_uuid", "gear_name", "activity_type", "activity_types"),
        "create": (
            "brand", "model", "name", "first_use_date", "max_usage_distance_km",
            "notes", "activity_types",
        ),
        "confirm": (
            "activity_id", "gear_uuid", "gear_name", "distance_m", "symptoms",
            "wear_notes", "source", "evidence_ref",
        ),
        "revoke": ("activity_id", "reason", "source"),
        "note": (
            "gear_uuid", "gear_name", "activity_id", "note_type", "text",
            "source", "evidence_ref",
        ),
        "set_preference": (
            "training_type", "gear_uuid", "gear_name", "source", "evidence_ref",
        ),
        "tag": (
            "gear_uuid", "gear_name", "usage_tags", "source", "evidence_ref",
        ),
    }
    payload: dict[str, Any] = {"action": action}
    for key in keys_by_action[action]:
        payload[key] = _json_safe(values.get(key))
    return payload


def _dispatch(get_client: Callable[[], Any], **values: Any) -> dict[str, Any]:
    action = _canonical_action(values.get("action"))
    dry_run = _check_dry_run(values.get("dry_run"))
    operation_id = values.get("operation_id")
    if not isinstance(operation_id, str):
        raise ShoesError("invalid_operation_id")

    if action in READ_ACTIONS:
        if action == "list":
            if type(values.get("include_stats")) is not bool:
                raise ShoesError("include_stats_must_be_boolean")
            return _action_list(get_client(), include_stats=values["include_stats"])
        if action == "inspect_activity":
            return _action_inspect_activity(get_client(), values.get("activity_id"))
        if action == "ledger":
            limit = _positive_int(values.get("limit"), "invalid_limit", 1, 1000)
            activity_filter = None
            if values.get("activity_id") not in (None, 0):
                activity_filter = _require_activity_id(values["activity_id"])
            return _action_ledger(limit=limit, activity_filter=activity_filter)
        if action == "history":
            limit = _positive_int(values.get("limit"), "invalid_limit", 1, 1000)
            return _action_history(
                get_client(), values.get("gear_uuid"), values.get("gear_name"), limit=limit
            )
        if action == "recent":
            days = _positive_int(values.get("days"), "invalid_days", 1, 365)
            limit = _positive_int(values.get("limit"), "invalid_limit", 1, 1000)
            return _action_recent(
                get_client(), days=days, limit=limit, as_of=values.get("as_of")
            )
        if action == "suggest":
            return _action_suggest(get_client(), values.get("training_type"))
        if action == "preferences":
            return _action_preferences()

    params = _request_params(action, values)
    gv = values
    if action == "assign":
        def preview() -> dict[str, Any]:
            return _preview_assign(get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"])

        def apply() -> dict[str, Any]:
            return _apply_assign(get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"])
    elif action == "replace":
        def preview() -> dict[str, Any]:
            return _preview_replace(get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"])

        def apply() -> dict[str, Any]:
            return _apply_replace(get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"])
    elif action == "default":
        def preview() -> dict[str, Any]:
            return _preview_default(
                get_client(), gv["activity_type"], gv["activity_types"],
                gv["gear_uuid"], gv["gear_name"],
            )

        def apply() -> dict[str, Any]:
            return _apply_default(
                get_client(), gv["activity_type"], gv["activity_types"],
                gv["gear_uuid"], gv["gear_name"],
            )
    elif action == "create":
        def preview() -> dict[str, Any]:
            return _preview_create(
                get_client(), gv["brand"], gv["model"], gv["name"],
                gv["first_use_date"], gv["max_usage_distance_km"], gv["notes"],
                gv["activity_types"],
            )

        def apply() -> dict[str, Any]:
            return _apply_create(
                get_client(), gv["brand"], gv["model"], gv["name"],
                gv["first_use_date"], gv["max_usage_distance_km"], gv["notes"],
                gv["activity_types"],
            )
    elif action == "confirm":
        def preview() -> dict[str, Any]:
            return _preview_confirm(
                get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"],
                gv["distance_m"], gv["symptoms"], gv["wear_notes"], gv["source"],
                gv["evidence_ref"],
            )

        def apply() -> dict[str, Any]:
            return _apply_confirm(
                get_client(), gv["activity_id"], gv["gear_uuid"], gv["gear_name"],
                gv["distance_m"], gv["symptoms"], gv["wear_notes"], gv["source"],
                gv["evidence_ref"],
            )
    elif action == "revoke":
        def preview() -> dict[str, Any]:
            return _preview_revoke(gv["activity_id"], gv["reason"], gv["source"])

        def apply() -> dict[str, Any]:
            return _apply_revoke(gv["activity_id"], gv["reason"], gv["source"])
    elif action == "note":
        def preview() -> dict[str, Any]:
            return _preview_note(
                get_client, activity_id=gv["activity_id"], gear_uuid=gv["gear_uuid"],
                gear_name=gv["gear_name"], note_type=gv["note_type"], text=gv["text"],
                source=gv["source"], evidence_ref=gv["evidence_ref"],
            )

        def apply() -> dict[str, Any]:
            return _apply_note(
                get_client, activity_id=gv["activity_id"], gear_uuid=gv["gear_uuid"],
                gear_name=gv["gear_name"], note_type=gv["note_type"], text=gv["text"],
                source=gv["source"], evidence_ref=gv["evidence_ref"],
            )
    elif action == "set_preference":
        def preview() -> dict[str, Any]:
            return _preview_set_preference(
                get_client(), gv["training_type"], gv["gear_uuid"], gv["gear_name"],
                gv["source"], gv["evidence_ref"],
            )

        def apply() -> dict[str, Any]:
            return _apply_set_preference(
                get_client(), gv["training_type"], gv["gear_uuid"], gv["gear_name"],
                gv["source"], gv["evidence_ref"],
            )
    elif action == "tag":
        def preview() -> dict[str, Any]:
            return _preview_usage_tags(
                get_client(), gv["gear_uuid"], gv["gear_name"], gv["usage_tags"],
                gv["source"], gv["evidence_ref"],
            )

        def apply() -> dict[str, Any]:
            return _apply_usage_tags(
                get_client(), gv["gear_uuid"], gv["gear_name"], gv["usage_tags"],
                gv["source"], gv["evidence_ref"],
            )
    else:  # pragma: no cover - guarded by canonical action table
        raise ShoesError("unsupported_action")

    return guarded("manage_running_shoes", operation_id, dry_run, params, preview, apply)


def register(app: Any, client: Callable[[], Any]) -> Any:
    """Register ``manage_running_shoes`` on a raw FastMCP app.

    ``client`` is a zero-argument callable returning a Garmin client; it is
    invoked lazily, so the local ledger and preview validation only touch the
    network when the requested action actually needs it.
    """

    @app.tool(structured_output=False)
    def manage_running_shoes(
        action: str,
        activity_id: int = 0,
        gear_uuid: str = "",
        gear_name: str = "",
        activity_type: str = "running",
        activity_types: list[str] | None = None,
        training_type: str = "",
        usage_tags: list[str] | None = None,
        brand: str = "",
        model: str = "",
        name: str = "",
        first_use_date: str = "",
        max_usage_distance_km: float | None = None,
        notes: str = "",
        distance_m: float | None = None,
        symptoms: list[str] | str | None = None,
        wear_notes: str = "",
        source: str = "",
        evidence_ref: str = "",
        reason: str = "",
        note_type: str = "",
        text: str = "",
        days: int = 30,
        limit: int = 50,
        include_stats: bool = True,
        as_of: str = "",
        dry_run: bool = True,
        operation_id: str = "",
    ) -> str:
        """Manage running shoes with a confirmed local mileage ledger.

        Actions: list, inspect_activity, assign, replace, default, create,
        history, ledger, confirm, revoke, note, recent, suggest, preferences,
        set_preference, tag. All remote/local writes default to dry_run=True
        preview; actual writes need dry_run=False and a unique operation_id.
        Garmin associations/defaults never infer actual wear; only explicit
        confirmations count as confirmed mileage. Suggestions use only explicit
        local preferences/usage tags for easy/interval/race/long, never pace.
        """
        values = {
            "action": action,
            "activity_id": activity_id,
            "gear_uuid": gear_uuid,
            "gear_name": gear_name,
            "activity_type": activity_type,
            "activity_types": activity_types,
            "training_type": training_type,
            "usage_tags": usage_tags,
            "brand": brand,
            "model": model,
            "name": name,
            "first_use_date": first_use_date,
            "max_usage_distance_km": max_usage_distance_km,
            "notes": notes,
            "distance_m": distance_m,
            "symptoms": symptoms,
            "wear_notes": wear_notes,
            "source": source,
            "evidence_ref": evidence_ref,
            "reason": reason,
            "note_type": note_type,
            "text": text,
            "days": days,
            "limit": limit,
            "include_stats": include_stats,
            "as_of": as_of,
            "dry_run": dry_run,
            "operation_id": operation_id,
        }
        try:
            result = _dispatch(client, **values)
        except ShoesError as exc:
            result = _rejected(exc.code)
            if exc.detail:
                result["detail"] = exc.detail
        except Exception as exc:
            result = {
                "status": "error",
                "error_type": _error_category(exc),
                "exception": type(exc).__name__,
            }
        try:
            return json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception:
            return json.dumps({
                "status": "error",
                "error_type": "result_not_json_serializable",
            }, ensure_ascii=False)

    return app

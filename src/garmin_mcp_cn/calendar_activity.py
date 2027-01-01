"""Preview-first scheduling for project workouts and metadata editing for finished activities.

Only verified Garmin endpoints/libraries are used:
- garminconnect: get_workout_by_id, get_scheduled_workouts, schedule_workout,
  query_garmin_graphql, get_activity, set_activity_name, set_activity_description
- the verified partial activity PUT for summaryDTO.directWorkoutRpe /
  summaryDTO.directWorkoutFeel (same payload as upstream activity_management.py)
- the project-owned custom workout send workflow (自建课程.manage action="send")

No activity deletion, FIT writes, template deletion, unscheduling, or generic
endpoint tool is exposed. Unsupported activity metadata fields are stored only
in an explicit project-local supplemental JSON ledger.
"""
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import re
import threading
import uuid

from mcp.types import ToolAnnotations

from .write_guard import guarded
from .workouts import (
    compact as _compact_workout,
    digest as _digest,
    manage as _manage_custom_workout,
)

from .paths import account_root
BASE = account_root()
REGISTRY_PATH = BASE / '自建课程登记.json'
WORKFLOW_AUDIT_ROOT = BASE / 'garmin connect' / 'MCP课程工作流'
LEDGER_PATH = BASE / 'garmin connect' / 'MCP活动补充台账.json'

TOOL_SCHEDULE = 'schedule_custom_workout'
TOOL_EDIT = 'edit_activity_metadata'

_DATE_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
_FEEL_VALUES = (0, 25, 50, 75, 100)
_ACTIVITY_ORDER = ('name', 'description', 'rpe_stored', 'feel')
_SEND_ACCEPTED_DELIVERIES = {'queued_for_next_sync', 'this_revision_already_queued'}
_WRITE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


class ActivityIdentityError(RuntimeError):
    """The activity response lacked a positive ID or returned another activity."""


def _json(result):
    return json.dumps(result, ensure_ascii=False, allow_nan=False)


def _first_present(*values):
    for value in values:
        if value is not None and value != '':
            return value
    return None


def _as_id(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _valid_date(value):
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError('invalid_calendar_date')
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError('invalid_calendar_date') from exc
    if parsed.isoformat() != value:
        raise ValueError('invalid_calendar_date')
    if parsed.year < 2000:
        raise ValueError('calendar_date_year_out_of_range')
    return parsed


def _resolve_client(source):
    if callable(source) and not any(
        callable(getattr(source, name, None))
        for name in ('get_activity', 'get_scheduled_workouts', 'get_workout_by_id')
    ):
        resolved = source()
    else:
        resolved = source
    if resolved is None:
        raise RuntimeError('garmin_client_unavailable')
    return resolved


def _load_registry():
    try:
        registry = json.loads(REGISTRY_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise ValueError('registered_workout_registry_missing') from exc
    except (OSError, ValueError) as exc:
        raise ValueError('registered_workout_registry_unreadable') from exc
    if not isinstance(registry, dict) or not isinstance(registry.get('workouts'), dict):
        raise ValueError('registered_workout_registry_invalid')
    device_id = registry.get('device_id')
    if type(device_id) is not int or device_id <= 0:
        raise ValueError('registered_workout_device_id_invalid')
    return registry


def _registered_workout(registry, workout_id):
    if type(workout_id) is not int or workout_id <= 0:
        raise ValueError('invalid_workout_id')
    item = registry['workouts'].get(str(workout_id))
    if not isinstance(item, dict):
        raise ValueError('workout_not_registered')
    if item.get('deleted'):
        raise ValueError('workout_already_deleted')
    return item


def _fetch_workout(garmin, workout_id):
    workout = garmin.get_workout_by_id(workout_id)
    if not isinstance(workout, dict):
        raise RuntimeError('workout_response_invalid')
    returned_id = _as_id(workout.get('workoutId'))
    if returned_id is not None and returned_id != workout_id:
        raise RuntimeError('workout_id_mismatch')
    name = workout.get('workoutName')
    if not isinstance(name, str) or not name:
        name = None
    return workout, name


def _normalize_calendar_items(payload):
    # Fail closed: an unexpected {} or missing calendarItems must never look
    # like an empty calendar before an idempotency-sensitive schedule POST.
    if not isinstance(payload, dict):
        raise RuntimeError('calendar_response_invalid')
    if 'calendarItems' not in payload:
        raise RuntimeError('calendar_items_missing')
    items = payload.get('calendarItems')
    if not isinstance(items, list):
        raise RuntimeError('calendar_items_invalid')
    normalized = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item_type = raw.get('itemType')
        if item_type not in (None, 'workout'):
            continue
        nested_sources = [
            raw.get('workout'), raw.get('scheduledWorkout'), raw.get('workoutSchedule'),
            raw.get('metaData'),
        ]
        nested_sources = [value for value in nested_sources if isinstance(value, dict)]
        workout_id = _as_id(_first_present(
            raw.get('workoutId'),
            *(source.get('workoutId') for source in nested_sources),
        ))
        if workout_id is None:
            continue
        date_value = _first_present(
            raw.get('date'), raw.get('scheduleDate'), raw.get('calendarDate'),
            *(source.get('scheduleDate') for source in nested_sources),
        )
        raw_name = _first_present(
            raw.get('workoutName'), *(source.get('workoutName') for source in nested_sources)
        )
        normalized.append({
            'date': date_value if isinstance(date_value, str) else None,
            'workout_id': workout_id,
            'workout_name': raw_name if isinstance(raw_name, str) else None,
            'scheduled_workout_id': _as_id(_first_present(
                raw.get('scheduledWorkoutId'),
                *(source.get('scheduledWorkoutId') for source in nested_sources),
            )),
            'calendar_item_id': _as_id(_first_present(raw.get('id'), raw.get('calendarItemId'))),
            'associated_activity_id': _as_id(_first_present(
                raw.get('associatedActivityId'),
                *(source.get('associatedActivityId') for source in nested_sources),
            )),
            'sources': ['calendar'],
        })
    return normalized


def _normalize_summary_items(payload):
    # GraphQL null/missing data is treated as a failed read, not an empty day.
    # Only an explicit workoutScheduleSummariesScalar list (including []) is valid.
    if not isinstance(payload, dict):
        raise RuntimeError('schedule_summary_response_invalid')
    if payload.get('errors'):
        raise RuntimeError('schedule_summary_graphql_error')
    data = payload.get('data')
    if not isinstance(data, dict):
        raise RuntimeError('schedule_summary_data_missing')
    if 'workoutScheduleSummariesScalar' not in data:
        raise RuntimeError('schedule_summary_items_missing')
    items = data.get('workoutScheduleSummariesScalar')
    if not isinstance(items, list):
        raise RuntimeError('schedule_summary_items_invalid')
    normalized = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        normalized.append({
            'date': raw.get('scheduleDate') if isinstance(raw.get('scheduleDate'), str) else None,
            'workout_id': _as_id(raw.get('workoutId')),
            'workout_name': raw.get('workoutName') if isinstance(raw.get('workoutName'), str) else None,
            'scheduled_workout_id': _as_id(raw.get('scheduledWorkoutId')),
            'workout_uuid': raw.get('workoutUuid') if isinstance(raw.get('workoutUuid'), str) else None,
            'associated_activity_id': _as_id(raw.get('associatedActivityId')),
            'sources': ['schedule_summaries'],
        })
    return normalized


def _fetch_schedule_state(garmin, calendar_date):
    parsed = _valid_date(calendar_date)
    calendar_payload = garmin.get_scheduled_workouts(parsed.year, parsed.month)
    calendar_items = _normalize_calendar_items(calendar_payload)
    query_fn = getattr(garmin, 'query_garmin_graphql', None)
    if not callable(query_fn):
        raise RuntimeError('schedule_summary_api_unavailable')
    query = (
        'query{workoutScheduleSummariesScalar(startDate:"%s", endDate:"%s")}'
        % (calendar_date, calendar_date)
    )
    summary_payload = query_fn({'query': query})
    summary_items = _normalize_summary_items(summary_payload)
    return parsed, calendar_items, summary_items


def _clean_entry(entry):
    result = {
        'date': entry.get('date'),
        'workout_id': entry.get('workout_id'),
        'workout_name': entry.get('workout_name'),
        'scheduled_workout_id': entry.get('scheduled_workout_id'),
        'associated_activity_id': entry.get('associated_activity_id'),
        'sources': sorted(entry.get('sources') or []),
    }
    if entry.get('workout_uuid'):
        result['workout_uuid'] = entry['workout_uuid']
    return result


def _collect_matches(parsed_month, calendar_items, summary_items, workout_id, calendar_date):
    cal_matches = [
        entry for entry in calendar_items
        if entry.get('workout_id') == workout_id and entry.get('date') == calendar_date
    ]
    sum_matches = [
        entry for entry in summary_items
        if entry.get('workout_id') == workout_id and entry.get('date') == calendar_date
    ]
    merged = []
    by_sid = {}
    if sum_matches:
        for entry in sum_matches:
            sid = entry.get('scheduled_workout_id')
            if sid is not None and sid in by_sid:
                continue
            item = deepcopy(entry)
            merged.append(item)
            if sid is not None:
                by_sid[sid] = item
        for cal in cal_matches:
            sid = cal.get('scheduled_workout_id')
            if sid is not None:
                target = by_sid.get(sid)
                if (
                    target is None and len(cal_matches) == 1 and len(merged) == 1
                    and merged[0].get('scheduled_workout_id') is None
                ):
                    target = merged[0]
            else:
                target = next((m for m in merged if 'calendar' not in m['sources']), None)
                if target is None and len(cal_matches) == 1 and len(merged) == 1:
                    target = merged[0]
            if target is None:
                item = deepcopy(cal)
                item['sources'] = ['calendar']
                merged.append(item)
                continue
            target['sources'] = sorted(set(target['sources']) | {'calendar'})
            if target.get('associated_activity_id') is None and cal.get('associated_activity_id') is not None:
                target['associated_activity_id'] = cal['associated_activity_id']
            if not target.get('workout_name') and cal.get('workout_name'):
                target['workout_name'] = cal['workout_name']
            if target.get('scheduled_workout_id') is None and cal.get('scheduled_workout_id') is not None:
                target['scheduled_workout_id'] = cal['scheduled_workout_id']
    else:
        for cal in cal_matches:
            item = deepcopy(cal)
            item['sources'] = ['calendar']
            merged.append(item)
    return {
        'found': bool(merged),
        'entries': [_clean_entry(entry) for entry in merged],
        'duplicate_count': len(merged),
        'calendar_match_count': len(cal_matches),
        'summary_match_count': len(sum_matches),
        'readback': {
            'calendar_month': f'{parsed_month.year:04d}-{parsed_month.month:02d}',
            'calendar_items_checked': len(calendar_items),
            'summary_items_checked': len(summary_items),
            'matched_in_calendar': bool(cal_matches),
            'matched_in_summaries': bool(sum_matches),
        },
    }


def _numeric_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def _activity_type_and_start(activity, summary):
    """Support both legacy top-level fields and the live get_activity shape."""
    type_key = None
    for candidate in (
        activity.get('activityType'),
        activity.get('activityTypeDTO'),
        summary.get('activityType'),
        summary.get('activityTypeDTO'),
    ):
        if isinstance(candidate, dict):
            raw_type = candidate.get('typeKey')
            if isinstance(raw_type, str) and raw_type:
                type_key = raw_type
                break
    raw_start = _first_present(activity.get('startTimeLocal'), summary.get('startTimeLocal'))
    start_local = raw_start if isinstance(raw_start, str) and raw_start else None
    return type_key, start_local


def _activity_summary(activity, activity_id):
    summary = activity.get('summaryDTO') if isinstance(activity.get('summaryDTO'), dict) else {}
    type_key, start_local = _activity_type_and_start(activity, summary)
    raw_name = activity.get('activityName')
    return {
        'activity_id': activity_id,
        'name': raw_name if isinstance(raw_name, str) else None,
        'start_time_local': start_local,
        'activity_type': type_key,
        'distance_meters': _numeric_or_none(_first_present(activity.get('distance'), summary.get('distance'))),
        'duration_seconds': _numeric_or_none(_first_present(activity.get('duration'), summary.get('duration'))),
    }


def _completion_match(garmin, entries):
    if not entries:
        return {
            'state': 'not_scheduled',
            'completed': False,
            'associated_activity_id': None,
            'matched_by': None,
            'activity': None,
        }
    entry = next((item for item in entries if item.get('associated_activity_id') is not None), None)
    if entry is None:
        return {
            'state': 'not_completed',
            'completed': False,
            'associated_activity_id': None,
            'matched_by': None,
            'activity': None,
        }
    activity_id = entry['associated_activity_id']
    result = {
        'state': 'completed',
        'completed': True,
        'associated_activity_id': activity_id,
        'matched_by': 'garmin_scheduled_workout_associated_activity_id',
        'activity': None,
    }
    try:
        activity = garmin.get_activity(activity_id)
    except Exception as error:
        result['activity_lookup_error'] = type(error).__name__
        return result
    if not isinstance(activity, dict):
        result['activity_lookup_error'] = 'invalid_activity_response'
        return result
    returned_id = _as_id(activity.get('activityId'))
    if returned_id is None:
        result['activity_lookup_error'] = 'activity_id_missing'
        return result
    if returned_id != activity_id:
        result['activity_lookup_error'] = 'activity_id_mismatch'
        return result
    result['activity'] = _activity_summary(activity, activity_id)
    return result


def _send_preview(registry, item, workout):
    try:
        key = _digest({'workout': _compact_workout(workout), 'device_id': registry['device_id']})
        already_queued = item.get('last_sent_fingerprint') == key
    except Exception:
        already_queued = None
    return {
        'requested': True,
        'workflow': 'manage_custom_workout:send',
        'current_revision_already_queued': already_queued,
        'would_attempt_send': True if already_queued is None else not already_queued,
    }


def _send_with_custom_workflow(garmin, workout_id, operation_id):
    send_operation_id = 'calendar-send-' + hashlib.sha256(operation_id.encode('utf-8')).hexdigest()[:32]
    return _manage_custom_workout(
        garmin,
        'send',
        workout_id=workout_id,
        dry_run=False,
        operation_id=send_operation_id,
        registry_path=REGISTRY_PATH,
        audit_root=WORKFLOW_AUDIT_ROOT,
    )


def _compact_send_result(result, workout_id):
    return {
        'workflow': 'manage_custom_workout:send',
        'status': result.get('status'),
        'delivery': result.get('delivery'),
        'workout_id': result.get('workout_id', workout_id),
        'physical_watch_receipt_verified': False,
        'workflow_audit_path': result.get('audit_path'),
        'replayed': bool(result.get('replayed')) if 'replayed' in result else False,
        'reason': result.get('reason'),
        'error_type': result.get('error_type'),
    }


def _schedule_result(workout_id, workout_name, calendar_date, wrote, matches, completion, send_result=None):
    result = {
        'status': 'scheduled' if wrote else 'already_scheduled',
        'workout_id': workout_id,
        'workout_name': workout_name,
        'calendar_date': calendar_date,
        'schedule_write_performed': wrote,
        'readback_verified': True,
        'duplicate_count': matches['duplicate_count'],
        'scheduled_entries': matches['entries'],
        'readback': matches['readback'],
        'completion': completion,
        'send': None,
    }
    if send_result is not None:
        compact_send = _compact_send_result(send_result, workout_id)
        result['send'] = compact_send
        if compact_send['delivery'] is not None:
            result['delivery'] = compact_send['delivery']
        result['physical_watch_receipt_verified'] = False
    return result


def _edit_snapshot(activity, requested_id):
    if not isinstance(activity, dict):
        raise RuntimeError('activity_response_invalid')
    returned_id = _as_id(activity.get('activityId'))
    if returned_id is None:
        raise ActivityIdentityError('activity_id_missing')
    if returned_id != requested_id:
        raise ActivityIdentityError('activity_id_mismatch')
    summary = activity.get('summaryDTO') if isinstance(activity.get('summaryDTO'), dict) else {}
    rpe_raw = _first_present(summary.get('directWorkoutRpe'), activity.get('directWorkoutRpe'))
    if isinstance(rpe_raw, bool) or not isinstance(rpe_raw, (int, float)) or not math.isfinite(rpe_raw):
        rpe_raw = None
    else:
        rpe_raw = int(round(rpe_raw))
    feel_raw = _first_present(summary.get('directWorkoutFeel'), activity.get('directWorkoutFeel'))
    if isinstance(feel_raw, bool) or not isinstance(feel_raw, (int, float)) or not math.isfinite(feel_raw):
        feel_raw = None
    else:
        feel_raw = int(round(feel_raw))
    description = activity.get('description')
    if not isinstance(description, str):
        description = ''
    name = activity.get('activityName')
    if not isinstance(name, str):
        name = None
    type_key, start_local = _activity_type_and_start(activity, summary)
    return {
        'activity_id': requested_id,
        'name': name,
        'description': description,
        'rpe': _display_rpe(rpe_raw),
        'rpe_stored': rpe_raw,
        'feel': feel_raw,
        'activity_type': type_key,
        'start_time_local': start_local,
    }


def _display_rpe(stored):
    if stored is None:
        return None
    if stored % 10 == 0:
        return stored // 10
    return stored / 10


def _validate_edit_fields(fields):
    if not isinstance(fields, dict) or not fields:
        raise ValueError('fields_required_non_empty_object')
    try:
        json.dumps(fields, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError('fields_not_json_serializable') from exc
    canonical = {}
    unsupported = {}
    notes_alias = False
    for key in fields:
        if not isinstance(key, str) or not key or len(key) > 100:
            raise ValueError('invalid_field_name')
    if 'description' in fields and 'notes' in fields:
        raise ValueError('description_and_notes_conflict')
    for key, value in fields.items():
        if key == 'name':
            if not isinstance(value, str):
                raise ValueError('invalid_name')
            normalized = value.strip()
            if not normalized:
                raise ValueError('empty_activity_name')
            if len(normalized) > 200:
                raise ValueError('activity_name_too_long')
            canonical['name'] = normalized
        elif key in ('description', 'notes'):
            if not isinstance(value, str):
                raise ValueError('invalid_description')
            if len(value.encode('utf-16-le')) // 2 > 2000:
                raise ValueError('activity_description_too_long')
            canonical['description'] = value
            notes_alias = key == 'notes'
        elif key == 'rpe':
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError('invalid_rpe')
            if not 0 <= value <= 10:
                raise ValueError('rpe_out_of_range')
            stored = int(round(value * 10))
            if abs(value * 10 - stored) > 1e-9:
                raise ValueError('rpe_precision_must_be_at_most_one_decimal')
            canonical['rpe_stored'] = stored
        elif key == 'feel':
            if type(value) is not int or value not in _FEEL_VALUES:
                raise ValueError('invalid_feel')
            canonical['feel'] = value
        else:
            unsupported[key] = deepcopy(value)
    if unsupported:
        encoded = json.dumps(unsupported, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(encoded) > 65536:
            raise ValueError('supplemental_fields_too_large')
    return {
        'canonical': canonical,
        'unsupported': unsupported,
        'requested_keys': sorted(fields.keys()),
        'notes_alias': notes_alias,
    }


def _planned_activity_updates(snapshot, canonical):
    updates = {}
    changed = []
    unchanged = []
    for key in _ACTIVITY_ORDER:
        if key not in canonical:
            continue
        target = canonical[key]
        if key == 'name':
            if snapshot['name'] != target:
                updates['name'] = {'from': snapshot['name'], 'to': target}
                changed.append('name')
            else:
                unchanged.append('name')
        elif key == 'description':
            if snapshot['description'] != target:
                updates['description'] = {'from': snapshot['description'], 'to': target}
                changed.append('description')
            else:
                unchanged.append('description')
        elif key == 'rpe_stored':
            if snapshot['rpe_stored'] != target:
                updates['rpe'] = {
                    'from': snapshot['rpe'],
                    'to': _display_rpe(target),
                    'stored_from': snapshot['rpe_stored'],
                    'stored_to': target,
                }
                changed.append('rpe_stored')
            else:
                unchanged.append('rpe_stored')
        elif key == 'feel':
            if snapshot['feel'] != target:
                updates['feel'] = {'from': snapshot['feel'], 'to': target}
                changed.append('feel')
            else:
                unchanged.append('feel')
    return updates, changed, unchanged


def _label(field):
    return 'rpe' if field == 'rpe_stored' else field


def _activity_mismatches(snapshot, canonical):
    mismatches = {}
    if 'name' in canonical and snapshot['name'] != canonical['name']:
        mismatches['name'] = {'expected': canonical['name'], 'actual': snapshot['name']}
    if 'description' in canonical and snapshot['description'] != canonical['description']:
        mismatches['description'] = {'expected': canonical['description'], 'actual': snapshot['description']}
    if 'rpe_stored' in canonical and snapshot['rpe_stored'] != canonical['rpe_stored']:
        mismatches['rpe'] = {
            'expected': _display_rpe(canonical['rpe_stored']),
            'actual': snapshot['rpe'],
            'expected_stored': canonical['rpe_stored'],
            'actual_stored': snapshot['rpe_stored'],
        }
    if 'feel' in canonical and snapshot['feel'] != canonical['feel']:
        mismatches['feel'] = {'expected': canonical['feel'], 'actual': snapshot['feel']}
    return mismatches


def _put_activity_summary(garmin, activity_id, summary_fields):
    base = getattr(garmin, 'garmin_connect_activity', None)
    if not isinstance(base, str) or not base:
        base = '/activity-service/activity'
    url = f"{base.rstrip('/')}/{activity_id}"
    low_level = getattr(garmin, 'client', None)
    put = getattr(low_level, 'put', None)
    if not callable(put):
        raise RuntimeError('activity_summary_update_unavailable')
    body = {'activityId': activity_id, 'summaryDTO': summary_fields}
    return put('connectapi', url, json=body, api=True)


def _apply_activity_updates(garmin, activity_id, canonical, changed):
    changed_set = set(changed)
    if 'name' in changed_set:
        garmin.set_activity_name(activity_id, canonical['name'])
    if 'description' in changed_set:
        garmin.set_activity_description(activity_id, canonical['description'])
    if 'rpe_stored' in changed_set:
        _put_activity_summary(garmin, activity_id, {'directWorkoutRpe': canonical['rpe_stored']})
    if 'feel' in changed_set:
        _put_activity_summary(garmin, activity_id, {'directWorkoutFeel': canonical['feel']})


def _empty_ledger():
    return {'schema_version': 1, 'entries': []}


def _load_ledger_for_append():
    if not LEDGER_PATH.exists() and not LEDGER_PATH.is_symlink():
        return _empty_ledger()
    if LEDGER_PATH.is_symlink() or not LEDGER_PATH.is_file():
        raise RuntimeError('supplemental_ledger_invalid')
    try:
        ledger = json.loads(LEDGER_PATH.read_text(encoding='utf-8'))
    except Exception as exc:
        raise RuntimeError('supplemental_ledger_unreadable') from exc
    if (
        not isinstance(ledger, dict)
        or ledger.get('schema_version') != 1
        or not isinstance(ledger.get('entries'), list)
    ):
        raise RuntimeError('supplemental_ledger_invalid')
    return ledger


def _write_private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n'
    ).encode('utf-8')
    temp = path.with_name(
        f'.{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp'
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(temp, flags, 0o600)
    try:
        os.fchmod(fd, 0o600) if hasattr(os, 'fchmod') else None
        with os.fdopen(fd, 'wb') as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _append_supplemental(ledger, activity_id, unsupported, operation_id, garmin_modified):
    recorded_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    entry = {
        'activity_id': activity_id,
        'fields': unsupported,
        'recorded_at': recorded_at,
        'operation_id': operation_id,
        'source': TOOL_EDIT,
        'garmin_modified_in_same_request': bool(garmin_modified),
    }
    entry_id = hashlib.sha256(
        json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        .encode('utf-8')
    ).hexdigest()
    stored = {'entry_id': entry_id, **entry}
    ledger['entries'].append(stored)
    _write_private_json(LEDGER_PATH, ledger)
    return stored


def register(app, client):
    """Register the two preview-first write tools on a raw FastMCP app.

    ``client`` may be a zero-argument provider (the production server passes a
    lazy lambda) or an already-created Garmin-compatible client object.
    """

    def resolve_client():
        return _resolve_client(client)

    @app.tool(structured_output=False, annotations=_WRITE_ANNOTATIONS)
    def schedule_custom_workout(
        workout_id: int,
        calendar_date: str,
        send: bool = False,
        dry_run: bool = True,
        operation_id: str = '',
    ) -> str:
        """Schedule one project-registered custom workout to a Garmin calendar date.

        Preview is read-only and the default. Set dry_run=false with a unique
        operation_id to write. Existing same-workout/same-date entries are never
        duplicated. Set send=true to queue the workout through the existing custom
        workout workflow only after schedule readback succeeds.
        """
        try:
            _valid_date(calendar_date)
            if type(workout_id) is not int or workout_id <= 0:
                raise ValueError('invalid_workout_id')
            if type(send) is not bool:
                raise ValueError('send_must_be_boolean')
            registry = _load_registry()
            _registered_workout(registry, workout_id)
        except ValueError as error:
            return _json({'status': 'rejected', 'reason': str(error)})
        except Exception as error:
            return _json({
                'status': 'error',
                'reason': 'local_validation_failed',
                'error_type': type(error).__name__,
            })

        params = {'workout_id': workout_id, 'calendar_date': calendar_date, 'send': send}

        def preview():
            garmin = resolve_client()
            registry = _load_registry()
            item = _registered_workout(registry, workout_id)
            workout, workout_name = _fetch_workout(garmin, workout_id)
            parsed, calendar_items, summary_items = _fetch_schedule_state(garmin, calendar_date)
            matches = _collect_matches(
                parsed, calendar_items, summary_items, workout_id, calendar_date
            )
            completion = _completion_match(garmin, matches['entries'])
            send_info = (
                _send_preview(registry, item, workout)
                if send else {'requested': False}
            )
            return {
                'status': 'preview',
                'workout_id': workout_id,
                'workout_name': workout_name,
                'calendar_date': calendar_date,
                'already_scheduled': matches['found'],
                'duplicate_count': matches['duplicate_count'],
                'scheduled_entries': matches['entries'],
                'would_schedule': not matches['found'],
                'would_modify_schedule': not matches['found'],
                'readback': matches['readback'],
                'completion': completion,
                'send': send_info,
            }

        def apply():
            garmin = resolve_client()
            registry = _load_registry()
            _registered_workout(registry, workout_id)
            _, workout_name = _fetch_workout(garmin, workout_id)
            parsed, calendar_items, summary_items = _fetch_schedule_state(garmin, calendar_date)
            matches = _collect_matches(
                parsed, calendar_items, summary_items, workout_id, calendar_date
            )
            wrote = False
            if not matches['found']:
                garmin.schedule_workout(workout_id, calendar_date)
                wrote = True
                parsed, calendar_items, summary_items = _fetch_schedule_state(garmin, calendar_date)
                matches = _collect_matches(
                    parsed, calendar_items, summary_items, workout_id, calendar_date
                )
                if not matches['found']:
                    return {
                        'status': 'needs_reconciliation',
                        'reason': 'schedule_readback_not_found',
                        'workout_id': workout_id,
                        'workout_name': workout_name,
                        'calendar_date': calendar_date,
                        'schedule_write_performed': True,
                        'readback_verified': False,
                        'readback': matches['readback'],
                        'scheduled_entries': [],
                        'completion': _completion_match(garmin, []),
                        'send_attempted': False,
                    }
                if matches['duplicate_count'] > 1:
                    completion = _completion_match(garmin, matches['entries'])
                    return {
                        'status': 'needs_reconciliation',
                        'reason': 'duplicate_entries_after_schedule',
                        'workout_id': workout_id,
                        'workout_name': workout_name,
                        'calendar_date': calendar_date,
                        'schedule_write_performed': True,
                        'readback_verified': True,
                        'duplicate_count': matches['duplicate_count'],
                        'scheduled_entries': matches['entries'],
                        'readback': matches['readback'],
                        'completion': completion,
                        'send_attempted': False,
                    }
            completion = _completion_match(garmin, matches['entries'])
            send_result = None
            if send:
                send_result = _send_with_custom_workflow(garmin, workout_id, operation_id)
                if not isinstance(send_result, dict):
                    return {
                        'status': 'needs_reconciliation',
                        'reason': 'send_workflow_result_invalid',
                        'workout_id': workout_id,
                        'calendar_date': calendar_date,
                        'schedule_write_performed': wrote,
                        'readback_verified': True,
                        'scheduled_entries': matches['entries'],
                        'completion': completion,
                        'send_attempted': True,
                    }
                delivery = send_result.get('delivery')
                if send_result.get('status') == 'needs_reconciliation':
                    return {
                        'status': 'needs_reconciliation',
                        'reason': send_result.get('reason') or 'send_needs_reconciliation',
                        'error_type': send_result.get('error_type'),
                        'workout_id': workout_id,
                        'calendar_date': calendar_date,
                        'schedule_write_performed': wrote,
                        'readback_verified': True,
                        'scheduled_entries': matches['entries'],
                        'completion': completion,
                        'send_attempted': True,
                        'send': _compact_send_result(send_result, workout_id),
                    }
                if delivery not in _SEND_ACCEPTED_DELIVERIES:
                    return {
                        'status': 'needs_reconciliation',
                        'reason': 'send_workflow_result_unrecognized',
                        'workout_id': workout_id,
                        'calendar_date': calendar_date,
                        'schedule_write_performed': wrote,
                        'readback_verified': True,
                        'scheduled_entries': matches['entries'],
                        'completion': completion,
                        'send_attempted': True,
                        'send': _compact_send_result(send_result, workout_id),
                    }
            return _schedule_result(
                workout_id, workout_name, calendar_date, wrote, matches, completion, send_result
            )

        return _json(guarded(
            TOOL_SCHEDULE, operation_id, dry_run, params, preview, apply
        ))

    @app.tool(structured_output=False, annotations=_WRITE_ANNOTATIONS)
    def edit_activity_metadata(
        activity_id: int,
        fields: dict | None = None,
        dry_run: bool = True,
        operation_id: str = '',
    ) -> str:
        """Edit supported metadata of one finished Garmin activity.

        Supported fields: name, description (notes alias), rpe (0-10, at most
        one decimal), feel (0/25/50/75/100). Any other field is recorded only in
        the project-local supplemental ledger and is never sent to Garmin.
        Preview is read-only and the default; set dry_run=false with a unique
        operation_id to write.
        """
        try:
            if type(activity_id) is not int or activity_id <= 0:
                raise ValueError('invalid_activity_id')
            parsed_fields = _validate_edit_fields(fields)
            if parsed_fields['unsupported']:
                _load_ledger_for_append()
        except ValueError as error:
            return _json({'status': 'rejected', 'reason': str(error)})
        except Exception as error:
            return _json({
                'status': 'error',
                'reason': 'local_validation_failed',
                'error_type': type(error).__name__,
            })

        fields_copy = deepcopy(fields)
        canonical = parsed_fields['canonical']
        unsupported = parsed_fields['unsupported']
        params = {'activity_id': activity_id, 'fields': fields_copy}

        def preview():
            garmin = resolve_client()
            activity = garmin.get_activity(activity_id)
            try:
                snapshot = _edit_snapshot(activity, activity_id)
            except ActivityIdentityError as error:
                return {
                    'status': 'error',
                    'reason': str(error),
                    'error_type': type(error).__name__,
                    'activity_id': activity_id,
                    'would_modify_garmin': False,
                }
            updates, changed, unchanged = _planned_activity_updates(snapshot, canonical)
            return {
                'status': 'preview',
                'activity_id': activity_id,
                'current': {k: v for k, v in snapshot.items() if k != 'rpe_stored'},
                'requested_fields': parsed_fields['requested_keys'],
                'garmin_fields': [_label(key) for key in _ACTIVITY_ORDER if key in canonical],
                'garmin_updates': updates,
                'would_modify_garmin': bool(changed),
                'unchanged_garmin_fields': [_label(key) for key in unchanged],
                'notes_alias_used': parsed_fields['notes_alias'],
                'supplemental': {
                    'would_record': bool(unsupported),
                    'fields': sorted(unsupported),
                    'path': str(LEDGER_PATH),
                    'garmin_synced': False,
                },
            }

        def apply():
            garmin = resolve_client()
            ledger = _load_ledger_for_append() if unsupported else None
            activity = garmin.get_activity(activity_id)
            try:
                before = _edit_snapshot(activity, activity_id)
            except ActivityIdentityError as error:
                return {
                    'status': 'needs_reconciliation',
                    'reason': str(error),
                    'error_type': type(error).__name__,
                    'activity_id': activity_id,
                    'garmin_write_attempted': False,
                }
            updates, changed, unchanged = _planned_activity_updates(before, canonical)
            if changed:
                _apply_activity_updates(garmin, activity_id, canonical, changed)
                after_activity = garmin.get_activity(activity_id)
                after = _edit_snapshot(after_activity, activity_id)
                mismatches = _activity_mismatches(after, canonical)
                if mismatches:
                    return {
                        'status': 'needs_reconciliation',
                        'reason': 'activity_readback_mismatch',
                        'activity_id': activity_id,
                        'garmin_write_attempted': True,
                        'changed_fields': [_label(key) for key in changed],
                        'mismatches': mismatches,
                        'garmin_before': {k: v for k, v in before.items() if k != 'rpe_stored'},
                        'garmin_after': {k: v for k, v in after.items() if k != 'rpe_stored'},
                    }
            else:
                after = before
            entry = None
            if unsupported:
                entry = _append_supplemental(
                    ledger, activity_id, unsupported, operation_id, bool(changed)
                )
            if changed:
                status = 'updated'
            elif unsupported:
                status = 'supplemental_recorded'
            else:
                status = 'unchanged'
            return {
                'status': status,
                'activity_id': activity_id,
                'garmin_modified': bool(changed),
                'garmin_readback_verified': True,
                'changed_fields': [_label(key) for key in changed],
                'unchanged_fields': [_label(key) for key in unchanged],
                'garmin_before': {k: v for k, v in before.items() if k != 'rpe_stored'},
                'garmin_after': {k: v for k, v in after.items() if k != 'rpe_stored'},
                'notes_alias_used': parsed_fields['notes_alias'],
                'supplemental': {
                    'recorded': bool(entry),
                    'fields': sorted(unsupported),
                    'path': str(LEDGER_PATH) if unsupported else None,
                    'entry_id': entry['entry_id'] if entry else None,
                    'garmin_synced': False,
                },
            }

        return _json(guarded(
            TOOL_EDIT, operation_id, dry_run, params, preview, apply
        ))

    return app

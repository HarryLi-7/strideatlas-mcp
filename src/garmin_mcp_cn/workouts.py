"""Compact, audited operations on workouts created by this project only."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
import argparse
from . import locks as fcntl
import hashlib
import json
import math
import os
import re

from .paths import account_root
BASE = account_root()
REGISTRY = BASE / '自建课程登记.json'
AUDIT = BASE / 'garmin connect' / 'MCP课程工作流'
KINDS = {'warmup': 1, 'cooldown': 2, 'interval': 3, 'recovery': 4, 'rest': 5}
SPORT = {'sportTypeId': 1, 'sportTypeKey': 'running'}
LEAF_FIELDS = {'kind', 'seconds', 'meters', 'lap_button', 'note', 'pace', 'hr'}
REPEAT_FIELDS = {'kind', 'iterations', 'steps'}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    temp.chmod(0o600)
    os.replace(temp, path)


def snapshot(root, value):
    path = root / '原始内容' / f'{digest(value)}.json'
    if not path.exists():
        write(path, value)
    return str(path)


def text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('invalid_text')
    return value


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError('invalid_positive_number')
    return float(value)


def _build_leaf_step(data, index):
    if not isinstance(data, dict) or set(data) - LEAF_FIELDS:
        raise ValueError('unsupported_step_fields')
    kind = data.get('kind')
    if kind not in KINDS or ('pace' in data and 'hr' in data):
        raise ValueError('invalid_step_target')
    present_ends = [key for key in ('seconds', 'meters', 'lap_button') if key in data]
    if len(present_ends) != 1:
        raise ValueError('exactly_one_end_condition_required')
    unit = present_ends[0]
    if unit == 'lap_button':
        if data['lap_button'] is not True:
            raise ValueError('invalid_lap_button')
        end_condition = {'conditionTypeId': 1, 'conditionTypeKey': 'lap.button'}
        end_value = None
    else:
        value = number(data[unit])
        if unit == 'seconds' and value > 86400:
            raise ValueError('step_too_long')
        end_condition = {'conditionTypeId': 2 if unit == 'seconds' else 3,
                         'conditionTypeKey': 'time' if unit == 'seconds' else 'distance'}
        end_value = value
    result = {'type': 'ExecutableStepDTO', 'stepOrder': index,
              'stepType': {'stepTypeId': KINDS[kind], 'stepTypeKey': kind},
              'endCondition': end_condition,
              'endConditionValue': end_value, 'description': text(data.get('note', ''), 512),
              'targetType': {'workoutTargetTypeId': 1, 'workoutTargetTypeKey': 'no.target'}}
    for key, tid, tkey in [('pace', 6, 'pace.zone'), ('hr', 4, 'heart.rate.zone')]:
        if key not in data:
            continue
        bounds = data[key]
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise ValueError('target_requires_two_bounds')
        low, high = map(number, bounds)
        if low > high:
            raise ValueError('target_bounds_reversed')
        values = (1000 / high, 1000 / low) if key == 'pace' else (low, high)
        result.update(targetType={'workoutTargetTypeId': tid, 'workoutTargetTypeKey': tkey},
                      targetValueOne=values[0], targetValueTwo=values[1])
    return result


def step(data, index):
    return _build_leaf_step(data, index)


def _build_steps(spec_steps):
    if not isinstance(spec_steps, list) or not 1 <= len(spec_steps) <= 50:
        raise ValueError('invalid_steps')
    dtos = []
    order = 1
    total_dto_count = 0
    for item in spec_steps:
        if not isinstance(item, dict):
            raise ValueError('unsupported_step_fields')
        if item.get('kind') == 'repeat':
            if set(item) - REPEAT_FIELDS:
                raise ValueError('unsupported_step_fields')
            iterations = item.get('iterations')
            if type(iterations) is not int or not 1 <= iterations <= 99:
                raise ValueError('invalid_repeat_iterations')
            nested_specs = item.get('steps')
            if not isinstance(nested_specs, list) or not 1 <= len(nested_specs) <= 20:
                raise ValueError('invalid_steps')
            group_order = order
            order += 1
            total_dto_count += 1
            children = []
            for child in nested_specs:
                if not isinstance(child, dict):
                    raise ValueError('unsupported_step_fields')
                if child.get('kind') == 'repeat':
                    raise ValueError('nested_repeat_not_supported')
                children.append(_build_leaf_step(child, order))
                order += 1
                total_dto_count += 1
            dtos.append({
                'type': 'RepeatGroupDTO',
                'stepOrder': group_order,
                'stepType': {'stepTypeId': 6, 'stepTypeKey': 'repeat'},
                'numberOfIterations': iterations,
                'smartRepeat': False,
                'endCondition': {'conditionTypeId': 7, 'conditionTypeKey': 'iterations'},
                'endConditionValue': float(iterations),
                'workoutSteps': children,
            })
        else:
            dtos.append(_build_leaf_step(item, order))
            order += 1
            total_dto_count += 1
    if total_dto_count > 50:
        raise ValueError('invalid_steps')
    return dtos


def _iter_leaf_dtos(steps):
    for s in steps:
        if s.get('type') == 'RepeatGroupDTO' or (s.get('stepType') or {}).get('stepTypeKey') == 'repeat':
            yield from _iter_leaf_dtos(s.get('workoutSteps') or [])
        else:
            yield s


def _compact_step(s, allow_repeat=True):
    stype = s.get('stepType') or {}
    skey = stype.get('stepTypeKey')
    sid = stype.get('stepTypeId')
    if s.get('type') == 'RepeatGroupDTO' or skey == 'repeat':
        if not allow_repeat or skey != 'repeat' or sid != 6:
            raise ValueError('unsupported_step_structure')
        end_cond = s.get('endCondition') or {}
        if end_cond.get('conditionTypeKey') != 'iterations' or end_cond.get('conditionTypeId') != 7:
            raise ValueError('unsupported_step_structure')
        iters = s.get('numberOfIterations')
        end_val = s.get('endConditionValue')
        if iters is None and end_val is not None:
            iters = int(end_val)
        if type(iters) is not int or iters < 1:
            raise ValueError('unsupported_step_structure')
        if end_val is not None and float(end_val) != float(iters):
            raise ValueError('unsupported_step_structure')
        nested = s.get('workoutSteps') or []
        if not nested:
            raise ValueError('unsupported_step_structure')
        return {'kind': 'repeat', 'iterations': iters,
                'steps': [_compact_step(c, allow_repeat=False) for c in nested]}
    if skey not in KINDS or sid != KINDS[skey]:
        raise ValueError('unsupported_step_structure')
    end_cond = s.get('endCondition') or {}
    condition = end_cond.get('conditionTypeKey')
    expected_cid = {'lap.button': 1, 'time': 2, 'distance': 3}.get(condition)
    if not expected_cid or end_cond.get('conditionTypeId') != expected_cid:
        raise ValueError('unsupported_step_structure')
    if condition == 'lap.button':
        item = {'kind': skey, 'lap_button': True, 'note': s.get('description') or ''}
    else:
        item = {'kind': skey, 'seconds' if condition == 'time' else 'meters': float(s['endConditionValue']),
                'note': s.get('description') or ''}
    target_type = s.get('targetType') or {}
    target = target_type.get('workoutTargetTypeKey')
    if target_type.get('workoutTargetTypeId') != {'no.target': 1, 'pace.zone': 6, 'heart.rate.zone': 4}.get(target):
        raise ValueError('target_type_id_mismatch')
    if target == 'pace.zone':
        # Garmin rounds stored speed floats. Millisecond-per-km precision is
        # well below watch display precision and avoids false mismatches.
        item['pace'] = [round(1000 / s['targetValueTwo'], 3), round(1000 / s['targetValueOne'], 3)]
    elif target == 'heart.rate.zone' and s.get('zoneNumber') is None:
        item['hr'] = [s['targetValueOne'], s['targetValueTwo']]
    elif target != 'no.target':
        raise ValueError('unsupported_target')
    return item


def compact(workout):
    result = {'name': workout['workoutName'], 'description': workout.get('description') or '', 'steps': []}
    if workout['sportType']['sportTypeKey'] != 'running' or len(workout['workoutSegments']) != 1:
        raise ValueError('unsupported_workout_structure')
    for s in workout['workoutSegments'][0]['workoutSteps']:
        result['steps'].append(_compact_step(s, allow_repeat=True))
    return result


def _accumulate_summary(steps, multiplier=1):
    known_seconds = 0.0
    distance_meters = 0.0
    has_distance = False
    has_open_steps = False
    has_repeat = False
    expanded_count = 0
    for s in steps:
        if s['kind'] == 'repeat':
            has_repeat = True
            ks, dm, hd, ho, _, ec = _accumulate_summary(s['steps'], multiplier * s['iterations'])
            known_seconds += ks
            distance_meters += dm
            has_distance = has_distance or hd
            has_open_steps = has_open_steps or ho
            expanded_count += ec
        else:
            expanded_count += multiplier
            if 'seconds' in s:
                known_seconds += s['seconds'] * multiplier
            elif 'meters' in s:
                distance_meters += s['meters'] * multiplier
                has_distance = True
            elif s.get('lap_button'):
                has_open_steps = True
    return known_seconds, distance_meters, has_distance, has_open_steps, has_repeat, expanded_count


def patch(before, spec):
    if not isinstance(spec, dict) or set(spec) - {'name', 'description', 'notes', 'steps'}:
        raise ValueError('unsupported_workout_fields')
    result = deepcopy(before) if before else {'sportType': SPORT, 'workoutSegments': [{'segmentOrder': 1, 'sportType': SPORT}]}
    if 'name' in spec:
        result['workoutName'] = text(spec['name'], 64)
    if not result.get('workoutName', '').strip():
        raise ValueError('name_required')
    if 'description' in spec:
        result['description'] = text(spec['description'], 2000)
    segment = result['workoutSegments'][0]
    if 'steps' in spec:
        segment['workoutSteps'] = _build_steps(spec['steps'])
    steps = segment.get('workoutSteps', [])
    if not steps:
        raise ValueError('steps_required')
    leaf_steps = list(_iter_leaf_dtos(steps))
    if 'notes' in spec:
        if not isinstance(spec['notes'], list) or len(spec['notes']) != len(leaf_steps):
            raise ValueError('one_note_per_step_required')
        for s, note in zip(leaf_steps, spec['notes']):
            s['description'] = text(note, 512)
    data = compact(result)
    known_seconds, _, has_distance, has_open, _, _ = _accumulate_summary(data['steps'])
    if not has_distance and not has_open:
        result['estimatedDurationInSecs'] = known_seconds
    else:
        result.pop('estimatedDurationInSecs', None)
    return result


def summary(workout):
    data = compact(workout)
    steps = data['steps']
    known_seconds, distance_meters, has_distance, has_open, has_repeat, expanded_count = _accumulate_summary(steps)
    if not has_distance and not has_open:
        res = {'name': data['name'], 'seconds': known_seconds, 'step_count': len(steps)}
    else:
        res = {'name': data['name'], 'seconds': None, 'known_seconds': known_seconds}
        if has_distance:
            res['distance_meters'] = distance_meters
        if has_open:
            res['has_open_steps'] = True
        res['step_count'] = len(steps)
    if has_repeat:
        res['expanded_step_count'] = expanded_count
    return res


def is_404(error):
    from garminconnect.exceptions import GarminConnectNotFoundError
    for _ in range(8):
        if error is None:
            return False
        if isinstance(error, GarminConnectNotFoundError):
            return True
        if getattr(getattr(error, 'response', None), 'status_code', None) == 404:
            return True
        if re.search(r'\bAPI Error 404\b', str(error)):
            return True
        error = error.__cause__ or error.__context__
    return False


def classify_error(error):
    from garminconnect.exceptions import (
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
        GarminConnectTooManyRequestsError,
    )
    for _ in range(8):
        if error is None:
            break
        if is_404(error):
            return {'error_type': 'not_found_404', 'hint': 'Workout no longer exists on Garmin Connect.'}
        if isinstance(error, GarminConnectAuthenticationError) or re.search(r'\bAPI Error (401|403)\b', str(error)):
            return {'error_type': 'auth_expired_reauth_required',
                    'hint': 'Garmin Connect authentication expired or rejected; re-authenticate locally and do not auto-retry.'}
        if isinstance(error, GarminConnectTooManyRequestsError) or re.search(r'\bAPI Error 429\b', str(error)):
            return {'error_type': 'rate_limited_429',
                    'hint': 'Garmin Connect returned HTTP 429 rate limit; pause requests and wait before retrying.'}
        if isinstance(error, GarminConnectConnectionError):
            return {'error_type': 'connection_error',
                    'hint': 'Network/connection error reaching Garmin Connect.'}
        error = error.__cause__ or error.__context__
    return {'error_type': 'operation_failed', 'hint': 'Check audit record or network access.'}


def _pending_queue_snapshot(client, device_id):
    connectapi = getattr(client, 'connectapi', None)
    if not callable(connectapi):
        return {'checked': False, 'raw': None, 'pending_workout_messages': []}
    payload = connectapi('/device-service/devicemessage/messages')
    messages = payload.get('messages') if isinstance(payload, dict) else payload
    if not isinstance(messages, list):
        messages = []
    pending = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get('deviceId') not in (None, device_id):
            continue
        status = m.get('messageStatus')
        if status != 'new':
            continue
        mtype = m.get('messageType')
        hidden = bool(m.get('hidden'))
        if hidden and mtype == 'true_up':
            continue
        meta = m.get('metaData') if isinstance(m.get('metaData'), dict) else {}
        wid = m.get('metaDataId') if m.get('metaDataId') is not None else meta.get('metaDataId')
        mname = m.get('messageName') if m.get('messageName') is not None else meta.get('messageName')
        if mtype == 'workouts' or not hidden:
            pending.append({
                'message_id': m.get('messageId'),
                'type': mtype,
                'status': status,
                'workout_id': wid,
                'name': mname,
            })
    return {'checked': True, 'raw': payload, 'pending_workout_messages': pending}


def _device_last_sync(client):
    fn = getattr(client, 'get_device_last_used', None)
    if not callable(fn):
        return None
    try:
        info = fn()
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    ms = info.get('lastUsedDeviceUploadTime')
    if not isinstance(ms, (int, float)):
        return None
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone(timedelta(hours=8)))
    return dt.isoformat()


def _fetch_all_cloud_workouts(client):
    fn = getattr(client, 'get_workouts', None)
    if not callable(fn):
        return None
    workouts = []
    seen = set()
    start = 1
    page_size = 100
    while True:
        page = fn(start, page_size)
        if not isinstance(page, list):
            break
        new = [w for w in page if isinstance(w, dict) and w.get('workoutId') not in seen]
        if not new:
            break
        workouts.extend(new)
        seen.update(w.get('workoutId') for w in new)
        if len(page) < page_size:
            break
        start += page_size
    return workouts


def _reconcile(client, registry, registry_path, audit_root, dry_run, receipt_path, request):
    active_ids = [int(wid) for wid, item in registry['workouts'].items() if not item.get('deleted')]
    missing = []
    active_cloud = []
    for wid in sorted(active_ids):
        try:
            actual = client.get_workout_by_id(wid)
            active_cloud.append({'workout_id': wid, 'name': actual.get('workoutName')})
        except Exception as error:
            if not is_404(error):
                raise
            missing.append({'workout_id': wid, 'name': registry['workouts'][str(wid)].get('name')})

    unmanaged = []
    cloud_list = _fetch_all_cloud_workouts(client)
    if cloud_list is not None:
        known_ids = {int(k) for k in registry['workouts']}
        for w in cloud_list:
            cwid = w.get('workoutId')
            if isinstance(cwid, int) and cwid not in known_ids:
                unmanaged.append({'workout_id': cwid, 'name': w.get('workoutName')})

    queue_info = _pending_queue_snapshot(client, registry['device_id'])
    last_sync = _device_last_sync(client)
    base_result = {
        'active_registered_count': len(active_cloud),
        'missing_from_cloud': missing,
        'unmanaged_cloud_workouts': unmanaged,
        'pending_device_messages': queue_info['pending_workout_messages'],
        'last_upload_time': last_sync,
        'token_status': 'ok',
    }
    if dry_run:
        return {'status': 'reconcile_preview' if missing else 'in_sync', **base_result}

    receipt = {'request': request, 'status': 'started', 'at': datetime.now(timezone(timedelta(hours=8))).isoformat()}
    write(receipt_path, receipt)
    try:
        marked = []
        for entry in missing:
            swid = str(entry['workout_id'])
            registry['workouts'][swid]['deleted'] = True
            registry['workouts'][swid]['cloud_absent'] = True
            marked.append(entry)
        if marked:
            write(registry_path, registry)
        result = {'status': 'reconciled', 'marked_deleted': marked, **base_result, 'audit_path': str(receipt_path)}
        receipt.update(status='complete', result=result)
        write(receipt_path, receipt)
        return result
    except Exception as error:
        receipt.update(status='needs_reconciliation', error_type=type(error).__name__)
        write(receipt_path, receipt)
        return {'status': 'needs_reconciliation', 'error_type': type(error).__name__, 'audit_path': str(receipt_path)}


def manage(client, action, workout_id=0, spec=None, send=False, dry_run=True, operation_id='', registry_path=REGISTRY, audit_root=AUDIT):
    """All server changes require an operation ID; incomplete attempts are never retried automatically."""
    if type(send) is not bool or type(dry_run) is not bool or type(workout_id) is not int or workout_id < 0:
        raise ValueError('invalid_operation_parameters')
    if action not in {'inspect', 'reconcile', 'create', 'update', 'send', 'delete'}:
        raise ValueError('unsupported_action')
    if (action not in {'create', 'update'} and spec is not None) or (send and action not in {'create', 'update'}):
        raise ValueError('unexpected_parameters')
    if action == 'reconcile' and workout_id != 0:
        raise ValueError('unexpected_parameters')
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    with registry_path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = json.loads(registry_path.read_text(encoding='utf-8'))
        wid = str(workout_id)
        if action not in {'create', 'reconcile'} and wid not in registry['workouts']:
            raise ValueError('workout_not_managed_by_this_project')
        request = {'action': action, 'workout_id': workout_id, 'spec': spec, 'send': send}
        receipt_path = None
        if not dry_run and action != 'inspect':
            if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 100:
                raise ValueError('operation_id_required')
            receipt_path = audit_root / '操作' / f'{digest(operation_id)}.json'
            if receipt_path.exists():
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                if receipt['request'] != request:
                    raise ValueError('operation_id_reused_with_different_request')
                if receipt['status'] == 'complete':
                    return {**receipt['result'], 'replayed': True}
                return {'status': 'needs_reconciliation', 'audit_path': str(receipt_path)}
        if action == 'reconcile':
            return _reconcile(client, registry, registry_path, audit_root, dry_run, receipt_path, request)
        if action not in {'create', 'reconcile'} and registry['workouts'][wid].get('deleted'):
            raise ValueError('workout_already_deleted')
        before = None if action == 'create' else client.get_workout_by_id(workout_id)
        planned = patch(before, spec) if action in {'create', 'update'} else before
        info = summary(planned)
        changed = action == 'create' or (action == 'update' and compact(before) != compact(planned))
        if action == 'inspect' or dry_run:
            would_send = send or action == 'send'
            pending_conflict = False
            if would_send and action != 'create':
                key = digest({'workout': compact(planned), 'device_id': registry['device_id']})
                would_send = registry['workouts'][wid].get('last_sent_fingerprint') != key
                if would_send:
                    try:
                        qinfo = _pending_queue_snapshot(client, registry['device_id'])
                        pending_conflict = any(m.get('workout_id') == workout_id for m in qinfo['pending_workout_messages'])
                    except Exception:
                        pending_conflict = False
            res = {'status': 'inspected' if action == 'inspect' else 'preview', 'workout_id': workout_id,
                   **info, 'would_modify': changed or action == 'delete', 'would_send': would_send}
            if pending_conflict:
                res['pending_queue_conflict'] = True
            return res
        receipt = {'request': request, 'status': 'started', 'at': datetime.now(timezone(timedelta(hours=8))).isoformat()}
        if before:
            receipt['before_path'] = snapshot(audit_root, before)
        write(receipt_path, receipt)
        try:
            if action == 'create':
                created = client.upload_workout(planned)
                receipt['create_response_path'] = snapshot(audit_root, created)
                workout_id = int(created['workoutId']); wid = str(workout_id)
                registry['workouts'][wid] = {'created_by': 'project_workflow', 'deleted': False}
                write(registry_path, registry)
                receipt['created_workout_id'] = workout_id
                write(receipt_path, receipt)
            elif action == 'update' and changed:
                receipt['update_response_path'] = snapshot(audit_root, client.update_workout(workout_id, planned))
            if action == 'delete':
                receipt['delete_response_path'] = snapshot(audit_root, client.delete_workout(workout_id))
                try:
                    remaining = client.get_workout_by_id(workout_id)
                except Exception as error:
                    if not is_404(error):
                        raise
                    remaining = None
                if remaining and remaining.get('workoutId'):
                    raise RuntimeError('delete_not_verified')
                registry['workouts'][wid]['deleted'] = True
                result = {'status': 'deleted', 'workout_id': workout_id, **info}
            else:
                actual = client.get_workout_by_id(workout_id) if action in {'create', 'update'} else before
                receipt['after_path'] = snapshot(audit_root, actual)
                if compact(actual) != compact(planned):
                    raise RuntimeError('cloud_readback_mismatch')
                item = registry['workouts'][wid]
                item.update(name=actual['workoutName'], current_source=receipt['after_path'])
                result = {'status': 'created' if action == 'create' else ('updated' if changed else 'unchanged'), 'workout_id': workout_id, **summary(actual)}
                if send or action == 'send':
                    key = digest({'workout': compact(actual), 'device_id': registry['device_id']})
                    if item.get('last_sent_fingerprint') == key:
                        result['delivery'] = 'this_revision_already_queued'
                    else:
                        qinfo = _pending_queue_snapshot(client, registry['device_id'])
                        conflict = [m for m in qinfo['pending_workout_messages'] if m.get('workout_id') == workout_id]
                        if conflict:
                            receipt['pending_queue_snapshot_path'] = snapshot(audit_root, qinfo['raw'])
                            write(registry_path, registry)
                            receipt.update(status='needs_reconciliation', reason='pending_queue_conflict_for_workout')
                            write(receipt_path, receipt)
                            return {'status': 'needs_reconciliation', 'reason': 'pending_queue_conflict_for_workout',
                                    'pending_messages': conflict, 'workout_id': workout_id, 'audit_path': str(receipt_path)}
                        messages = client.push_workout_to_device(workout_id, registry['device_id'])
                        receipt['send_response_path'] = snapshot(audit_root, messages)
                        if not isinstance(messages, list) or len(messages) != 1 or messages[0].get('metaDataId') != workout_id or messages[0].get('deviceId') != registry['device_id'] or messages[0].get('messageStatus') != 'new' or messages[0].get('messageName') != actual['workoutName']:
                            raise RuntimeError('send_not_verified')
                        item.update(last_sent_fingerprint=key, last_message_id=messages[0]['messageId'])
                        result['delivery'] = 'queued_for_next_sync'
                        # Commit the send receipt immediately, so later local failures cannot queue it again.
                        write(registry_path, registry)
                    result['physical_watch_receipt_verified'] = False
            write(registry_path, registry)
            result['audit_path'] = str(receipt_path)
            receipt.update(status='complete', result=result)
            write(receipt_path, receipt)
            return result
        except Exception as error:
            receipt.update(status='needs_reconciliation', error_type=type(error).__name__)
            write(receipt_path, receipt)
            return {'status': 'needs_reconciliation', 'error_type': type(error).__name__, 'audit_path': str(receipt_path)}

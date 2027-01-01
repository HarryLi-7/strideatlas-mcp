"""Shared preview-first write guard with a private, locked, atomic audit trail.

Only standard-library modules are used.  The guard never calls Garmin APIs by
itself: callers pass two zero-argument callbacks returning dictionaries.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from . import locks as fcntl
import hashlib
import json
import os
import re
import threading
import uuid

from .paths import account_root
BASE = account_root()
AUDIT_ROOT = BASE / 'garmin connect' / 'MCP写入保护'

_OPERATION_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$')
_TOOL_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$')
_EXCEPTION_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_THREAD_LOCK = threading.Lock()
_SENSITIVE_KEYS = {
    'password', 'passwd', 'pwd', 'secret', 'token', 'access_token',
    'refresh_token', 'id_token', 'authorization', 'cookie', 'cookies',
    'credential', 'credentials', 'api_key', 'apikey', 'client_secret',
    'private_key', 'session',
}
_SENSITIVE_SUFFIXES = (
    '_password', '_passwd', '_secret', '_token', '_api_key', '_apikey',
    '_private_key', '_cookie', '_authorization', '_credential',
)


def _rejected(reason):
    return {'status': 'rejected', 'reason': reason}


def _needs_reconciliation(audit_path, reason, error_type=None):
    result = {
        'status': 'needs_reconciliation',
        'reason': reason,
        'audit_path': str(audit_path),
    }
    if error_type:
        result['error_type'] = error_type
    return result


def _safe_error_type(error):
    name = type(error).__name__
    return name if _EXCEPTION_NAME.fullmatch(name) else 'Exception'


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _digest(value):
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
        allow_nan=False,
    ).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _sensitive_key(key):
    if not isinstance(key, str):
        return False
    normalized = key.strip().lower().replace('-', '_')
    return normalized in _SENSITIVE_KEYS or normalized.endswith(_SENSITIVE_SUFFIXES)


def _redact(value):
    if isinstance(value, dict):
        return {
            key: '[REDACTED]' if _sensitive_key(key) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _prepare_private_dirs(root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    receipts = root / '操作'
    receipts.mkdir(exist_ok=True, mode=0o700)
    os.chmod(receipts, 0o700)
    return receipts


@contextmanager
def _exclusive_lock(root):
    receipts = _prepare_private_dirs(root)
    lock_path = root / '操作.lock'
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600) if hasattr(os, 'fchmod') else None
        with os.fdopen(fd, 'a+b') as handle:
            fd = None
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield receipts
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        if fd is not None:
            os.close(fd)


def _atomic_write(path, value):
    data = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                   allow_nan=False) + '\n'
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
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if fd is not None:
            os.close(fd)
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _receipt_path(receipts, operation_id):
    name = hashlib.sha256(operation_id.encode('utf-8')).hexdigest() + '.json'
    return receipts / name


def _handle_existing(path, tool, operation_id, params_sha256):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError('invalid audit path')
        receipt = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return _needs_reconciliation(path, 'audit_record_invalid')
    if (
        not isinstance(receipt, dict)
        or receipt.get('version') != 1
        or not isinstance(receipt.get('tool'), str)
        or not isinstance(receipt.get('operation_id'), str)
        or not isinstance(receipt.get('params_sha256'), str)
    ):
        return _needs_reconciliation(path, 'audit_record_invalid')
    if receipt['operation_id'] != operation_id:
        return _needs_reconciliation(path, 'audit_record_invalid')
    if receipt['tool'] != tool or receipt['params_sha256'] != params_sha256:
        return {
            'status': 'rejected',
            'reason': 'operation_id_reused_with_different_request',
            'audit_path': str(path),
        }
    if receipt.get('status') == 'complete':
        result = receipt.get('result')
        if not isinstance(result, dict):
            return _needs_reconciliation(path, 'audit_record_invalid')
        return {**result, 'replayed': True}
    outcome = _needs_reconciliation(
        path, 'operation_already_attempted',
        receipt.get('error_type') if isinstance(receipt.get('error_type'), str) else None,
    )
    return outcome


def _mark_uncertain(path, receipt, reason, error_type=None):
    receipt.update(status='needs_reconciliation', updated_at=_now())
    if error_type:
        receipt['error_type'] = error_type
    try:
        _atomic_write(path, receipt)
    except Exception:
        pass
    return _needs_reconciliation(path, reason, error_type)


def _execute(path, receipt, apply):
    try:
        result = apply()
    except Exception as error:
        return _mark_uncertain(
            path, receipt, 'apply_failed_outcome_unknown', _safe_error_type(error)
        )
    if not isinstance(result, dict):
        return _mark_uncertain(path, receipt, 'apply_returned_non_dict', 'InvalidResult')
    result = dict(_redact(result))
    result.setdefault('audit_path', str(path))
    if result.get('status') == 'needs_reconciliation':
        receipt.update(status='needs_reconciliation', updated_at=_now())
        try:
            _atomic_write(path, receipt)
        except Exception:
            pass
        return result
    try:
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except Exception:
        return _mark_uncertain(path, receipt, 'apply_result_not_serializable',
                               'UnserializableResult')
    receipt.update(status='complete', result=result, completed_at=_now())
    try:
        _atomic_write(path, receipt)
    except Exception:
        return _needs_reconciliation(path, 'audit_finalize_failed')
    return result


def guarded(tool: str, operation_id: str, dry_run: bool, params: dict,
            preview, apply) -> dict:
    """Run a read-only preview by default; require explicit False plus a unique ID to write.

    Callbacks take no arguments and return dictionaries.  ``preview`` is called
    only when ``dry_run`` is exactly ``True``.  A write attempt records a locked,
    private, atomic receipt before ``apply`` starts; a completed receipt replays
    the recorded result, while an interrupted or uncertain receipt is never
    executed again.
    """
    if type(dry_run) is not bool:
        return _rejected('dry_run_must_be_boolean')
    if not isinstance(tool, str) or not _TOOL_NAME.fullmatch(tool):
        return _rejected('invalid_tool')
    if not isinstance(params, dict):
        return _rejected('invalid_params')
    if dry_run:
        if not callable(preview):
            return _rejected('preview_not_callable')
        try:
            result = preview()
        except Exception as error:
            return {
                'status': 'error',
                'reason': 'preview_failed',
                'error_type': _safe_error_type(error),
            }
        if not isinstance(result, dict):
            return {'status': 'error', 'reason': 'invalid_preview_result'}
        return result
    if not isinstance(operation_id, str) or not operation_id:
        return _rejected('operation_id_required')
    if not _OPERATION_ID.fullmatch(operation_id):
        return _rejected('invalid_operation_id')
    if not callable(apply):
        return _rejected('apply_not_callable')
    try:
        params_sha256 = _digest(params)
    except Exception:
        return _rejected('params_not_json_serializable')
    with _THREAD_LOCK:
        try:
            with _exclusive_lock(Path(AUDIT_ROOT)) as receipts:
                path = _receipt_path(receipts, operation_id)
                if path.exists() or path.is_symlink():
                    return _handle_existing(path, tool, operation_id, params_sha256)
                receipt = {
                    'version': 1,
                    'tool': tool,
                    'operation_id': operation_id,
                    'params_sha256': params_sha256,
                    'status': 'started',
                    'started_at': _now(),
                }
                try:
                    _atomic_write(path, receipt)
                except Exception:
                    return {'status': 'error', 'reason': 'audit_write_failed'}
                return _execute(path, receipt, apply)
        except Exception:
            return {'status': 'error', 'reason': 'audit_unavailable'}

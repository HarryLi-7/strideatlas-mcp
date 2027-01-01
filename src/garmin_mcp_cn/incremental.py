"""One-click incremental Garmin China sync with preview, atomic manifest and archival.

The module is deliberately self-contained and offline-testable.  It only writes
inside the supplied ``root`` (the project's ``garmin connect/`` directory by
default); original FIT/ZIP files are never placed elsewhere.  Manual files such
as ``同步状态.json`` and the monthly training logs are read-only here.
"""
from __future__ import annotations

import errno
from . import locks as fcntl
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import zipfile
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from garmin_fit_sdk import Decoder, Stream
from .original import (
    GARMIN_ROOT,
    archive_original,
    safe_dir,
    sha,
    store,
)

TZ = timezone(timedelta(hours=8))
SCHEMA_VERSION = 1
MANIFEST_KIND = "garmin_incremental_sync_manifest"
STATE_FILENAME = "同步状态.json"
MANIFEST_REL = Path("增量同步") / "增量清单.json"
LOCK_REL = Path("增量同步") / ".incremental_sync.lock"
GENERATED_REL = Path("增量同步") / "生成记录"
RAW_REL = Path("MCP原始数据")

DATASETS = (
    "summary",
    "splits",
    "details",
    "gear",
    "exercise_sets",
    "typed_splits",
    "split_summaries",
    "weather",
    "hr_zones",
)
DATASET_METHODS = {
    "summary": ("get_activity", {}),
    "splits": ("get_activity_splits", {}),
    "details": ("get_activity_details", {"maxchart": 20000, "maxpoly": 4000}),
    "gear": ("get_activity_gear", {}),
    "exercise_sets": ("get_activity_exercise_sets", {}),
    "typed_splits": ("get_activity_typed_splits", {}),
    "split_summaries": ("get_activity_split_summaries", {}),
    "weather": ("get_activity_weather", {}),
    "hr_zones": ("get_activity_hr_in_timezones", {}),
}

MAX_PAGE_SIZE = 100
MAX_PAGES = 50
MAX_REFRESH_IDS = 50
MAX_SHOE_LABEL = 120
STOP_ERROR_TYPES = {
    "auth_expired_reauth_required",
    "rate_limited_429",
    "connection_error",
    "credential_field_detected",
}
REFRESH_REASONS = {
    "new",
    "list_record_changed",
    "refresh_requested",
    "recover_missing_entry",
}
SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "authorization",
    "cookie",
    "credential",
    "secret",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "email",
)


class SyncError(ValueError):
    """Controlled validation/state error safe to expose in JSON output."""

    def __init__(self, error_type: str, reason: str):
        super().__init__(reason)
        self.error_type = error_type
        self.reason = reason


class CredentialFieldDetected(ValueError):
    """Fail closed rather than persist credential-like fields."""


# ---------------------------------------------------------------------------
# Small serialization, safety and time helpers


def _now_iso(now: datetime | None = None) -> str:
    value = now or datetime.now(TZ)
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ)
    return value.astimezone(TZ).isoformat(timespec="seconds")


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    raise TypeError(f"unsupported_json_type:{type(value).__name__}")


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _compact_json(value: Any) -> str:
    return json.dumps(
        _plain(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _raw_json_bytes(value: Any) -> bytes:
    # Keep the same formatting as the existing save_activity_raw tool so an
    # identical API response reuses the same content-addressed file.
    return json.dumps(
        value, ensure_ascii=False, indent=2, allow_nan=False, default=_json_default
    ).encode("utf-8")


def _output_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            _plain(value),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def _reject_credentials(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if any(part in normalized for part in SENSITIVE_KEY_PARTS):
                raise CredentialFieldDetected("credential_field_detected")
            _reject_credentials(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_credentials(item)


def _is_under(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _safe_existing_file(path_value: Any, root: Path) -> Path | None:
    if not isinstance(path_value, (str, os.PathLike)) or not str(path_value):
        return None
    path = Path(path_value)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not _is_under(resolved, root):
        return None
    return resolved


def _classify_error(error: BaseException) -> dict[str, str]:
    if isinstance(error, SyncError):
        return {"error_type": error.error_type, "reason": error.reason}
    if isinstance(error, CredentialFieldDetected):
        return {
            "error_type": "credential_field_detected",
            "hint": "响应包含凭据类字段，已拒绝保存并停止后续请求。",
        }
    name = type(error).__name__.lower()
    message = str(error)
    if "credential" in name:
        return {
            "error_type": "credential_field_detected",
            "hint": "响应包含凭据类字段，已拒绝保存并停止后续请求。",
        }
    if "authentication" in name or "auth" in name or re.search(r"\b(?:API )?Error (?:401|403)\b", message):
        return {
            "error_type": "auth_expired_reauth_required",
            "hint": "佳明认证失效或被拒绝；请在官方渠道重新认证，不自动重试。",
        }
    if "toomanyrequests" in name or re.search(r"\b(?:API )?Error 429\b", message):
        return {
            "error_type": "rate_limited_429",
            "hint": "佳明接口限流；请暂停后稍后手动重试。",
        }
    if "connection" in name or "timeout" in name:
        return {
            "error_type": "connection_error",
            "hint": "连接佳明接口失败；保留待续状态，稍后手动重试。",
        }
    if "notfound" in name or re.search(r"\b404\b", message):
        return {"error_type": "not_found_404", "hint": "接口返回资源不存在。"}
    return {"error_type": "operation_failed", "hint": "操作失败；保留待续状态以便重试。"}


def _atomic_write_json(path: Path, value: Any, root: Path) -> None:
    if not _is_under(path, root):
        raise SyncError("path_escapes_root", "拒绝写入 garmin connect 根目录之外的路径")
    safe_dir(path.parent, root)
    if path.exists() and path.is_symlink():
        raise SyncError("unsafe_manifest_path", "清单路径是符号链接，拒绝覆盖")
    data = (
        json.dumps(
            _plain(value),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Arguments, state and manifest loading


def _validate_arguments(
    dry_run: Any,
    max_pages: Any,
    page_size: Any,
    refresh_ids: Any,
    shoe_confirmations: Any,
) -> tuple[bool, int, int, list[str], dict[str, str]]:
    if not isinstance(dry_run, bool):
        raise SyncError("invalid_arguments", "dry_run 必须是布尔值")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= MAX_PAGES:
        raise SyncError("invalid_arguments", f"max_pages 必须在 1..{MAX_PAGES} 之间")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise SyncError("invalid_arguments", f"page_size 必须在 1..{MAX_PAGE_SIZE} 之间")

    normalized_refresh: list[str] = []
    if refresh_ids is not None:
        if not isinstance(refresh_ids, (list, tuple)):
            raise SyncError("invalid_arguments", "refresh_ids 必须是活动 ID 列表")
        for raw in refresh_ids:
            aid = _normalize_id(raw)
            if aid is None:
                raise SyncError("invalid_arguments", "refresh_ids 包含无效活动 ID")
            if aid not in normalized_refresh:
                normalized_refresh.append(aid)
        if len(normalized_refresh) > MAX_REFRESH_IDS:
            raise SyncError("invalid_arguments", f"refresh_ids 最多 {MAX_REFRESH_IDS} 个")

    normalized_shoes: dict[str, str] = {}
    if shoe_confirmations is not None:
        if not isinstance(shoe_confirmations, dict):
            raise SyncError("invalid_arguments", "shoe_confirmations 必须是活动ID到鞋名的映射")
        if len(shoe_confirmations) > MAX_REFRESH_IDS:
            raise SyncError("invalid_arguments", f"shoe_confirmations 最多 {MAX_REFRESH_IDS} 项")
        for raw_id, raw_label in shoe_confirmations.items():
            aid = _normalize_id(raw_id)
            if aid is None:
                raise SyncError("invalid_arguments", "shoe_confirmations 包含无效活动 ID")
            if not isinstance(raw_label, str):
                raise SyncError("invalid_arguments", "鞋名必须是字符串")
            label = re.sub(r"\s+", " ", raw_label).strip()
            if not label or len(label) > MAX_SHOE_LABEL:
                raise SyncError("invalid_arguments", "鞋名不能为空且不超过 120 字符")
            normalized_shoes[aid] = label
    return dry_run, max_pages, page_size, normalized_refresh, normalized_shoes


def _normalize_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) > 0:
            return str(int(text))
    return None


def _load_recorded_ids(root: Path) -> tuple[set[str], str | None]:
    path = root / STATE_FILENAME
    # lexists catches broken symlinks: an existing-but-unreadable legacy state
    # must fail closed rather than look "missing" and trigger a mass download.
    if not os.path.lexists(path):
        return set(), "state_file_missing_treated_as_empty"
    if path.is_symlink() or not path.is_file():
        raise SyncError("invalid_sync_state", "同步状态不是普通文件")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SyncError("invalid_sync_state", "同步状态无法读取") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SyncError("invalid_sync_state", "同步状态 JSON 无法读取或解析") from exc
    if not isinstance(data, dict) or not isinstance(data.get("recorded_activity_ids"), list):
        raise SyncError("invalid_sync_state", "同步状态缺少 recorded_activity_ids 列表")
    result: set[str] = set()
    for item in data["recorded_activity_ids"]:
        aid = _normalize_id(item)
        if aid is None:
            raise SyncError("invalid_sync_state", "同步状态包含无效活动 ID")
        result.add(aid)
    return result, None


@contextmanager
def _hold_sync_lock(root: Path):
    """Hold a private non-blocking interprocess flock for one real sync."""
    lock_path = root / LOCK_REL
    if not _is_under(lock_path, root):
        raise SyncError("sync_lock_unavailable", "增量同步锁路径超出 garmin connect 根目录")
    safe_dir(lock_path.parent, root)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise SyncError("sync_lock_unavailable", "无法创建或打开增量同步锁文件") from exc
    locked = False
    try:
        try:
            os.fchmod(fd, 0o600) if hasattr(os, 'fchmod') else None
        except OSError as exc:
            raise SyncError("sync_lock_unavailable", "无法设置增量同步锁文件权限") from exc
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SyncError("sync_lock_unavailable", "增量同步锁路径不是普通文件")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            busy_codes = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}
            if exc.errno in busy_codes:
                raise SyncError(
                    "sync_lock_busy",
                    "另一增量同步进程正在运行；本次拒绝执行且未读取/写入清单或调用佳明接口",
                ) from exc
            raise SyncError("sync_lock_unavailable", "无法获取增量同步锁") from exc
        try:
            yield
        finally:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _default_manifest() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": MANIFEST_KIND,
        "source_state": STATE_FILENAME,
        "observed": {},
        "activities": {},
        "scan": {"checkpoint": None, "last_scan": None},
        "shoe_confirmations": {},
    }


def _load_manifest(root: Path) -> dict[str, Any]:
    path = root / MANIFEST_REL
    if not path.exists():
        return _default_manifest()
    if path.is_symlink() or not path.is_file():
        raise SyncError("invalid_incremental_manifest", "增量清单不是普通文件")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SyncError("invalid_incremental_manifest", "增量清单 JSON 无法读取或解析") from exc
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != SCHEMA_VERSION
        or data.get("kind") != MANIFEST_KIND
    ):
        raise SyncError("invalid_incremental_manifest", "增量清单版本或类型不匹配")
    for key in ("observed", "activities", "scan", "shoe_confirmations"):
        if not isinstance(data.get(key), dict):
            raise SyncError("invalid_incremental_manifest", f"增量清单字段 {key} 无效")
    for aid, entry in data["activities"].items():
        if _normalize_id(aid) != str(aid) or not isinstance(entry, dict):
            raise SyncError("invalid_incremental_manifest", "增量清单活动条目无效")
    checkpoint = data["scan"].get("checkpoint")
    if checkpoint is not None:
        if not isinstance(checkpoint, dict):
            raise SyncError("invalid_incremental_manifest", "增量清单翻页检查点无效")
        offset = checkpoint.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise SyncError("invalid_incremental_manifest", "增量清单翻页检查点偏移无效")
        prev_top = checkpoint.get("prev_top_ids")
        if prev_top is not None and not (
            isinstance(prev_top, list) and all(isinstance(x, str) for x in prev_top)
        ):
            raise SyncError("invalid_incremental_manifest", "增量清单翻页锚点无效")
    return data


# ---------------------------------------------------------------------------
# Activity list pagination / discovery


def _activity_id(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    for key in ("id", "activityId", "activity_id"):
        if key in record:
            aid = _normalize_id(record.get(key))
            if aid is not None:
                return aid
    return None


def _fetch_page(garmin: Any, offset: int, limit: int) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    raw = garmin.get_activities(start=offset, limit=limit)
    if isinstance(raw, dict):
        found = None
        for key in ("activities", "activityList", "results", "items"):
            if isinstance(raw.get(key), list):
                found = raw[key]
                break
        if found is None:
            raise SyncError("unexpected_activity_list_response", "活动列表接口返回了无法识别的结构")
        raw = found
    if not isinstance(raw, list):
        raise SyncError("unexpected_activity_list_response", "活动列表接口未返回列表")
    records: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        aid = _activity_id(item)
        if aid is None or aid in seen:
            continue
        seen.add(aid)
        records.append((aid, item))
    return records, len(raw)


def _list_fingerprint(record: dict[str, Any]) -> str:
    return sha(_compact_json(record).encode("utf-8"))


def _compact_list_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {}
    keys = (
        "id",
        "activityId",
        "activityName",
        "name",
        "type",
        "activityType",
        "activityTypeDTO",
        "eventType",
        "eventTypeDTO",
        "startTimeLocal",
        "startTimeGMT",
        "start_time",
        "startTime",
        "distance",
        "distance_meters",
        "duration",
        "duration_seconds",
        "movingDuration",
        "elapsedDuration",
        "calories",
        "averageHR",
        "avg_hr_bpm",
        "maxHR",
        "max_hr_bpm",
        "steps",
        "locationName",
    )
    compact = {key: _plain(record[key]) for key in keys if key in record}
    aid = _activity_id(record)
    if aid is not None:
        compact["id"] = int(aid)
    return compact


def _record_start_hint(record: Any) -> str:
    if not isinstance(record, dict):
        return ""
    for key in ("startTimeLocal", "startTimeGMT", "startTime", "start_time", "start_time_local"):
        value = record.get(key)
        if isinstance(value, str) and len(value.strip()) >= 10:
            return value.strip().replace("T", " ")[:19]
    return ""


def _entry_start_hint(entry: dict[str, Any]) -> str:
    derived = entry.get("derived")
    if isinstance(derived, dict):
        summary = derived.get("summary")
        if isinstance(summary, dict) and isinstance(summary.get("start_time_local"), str):
            return summary["start_time_local"][:19]
    return _record_start_hint(entry.get("list_record"))


def _entry_sort_key(aid: str, entry: dict[str, Any]) -> tuple[str, int]:
    hint = _entry_start_hint(entry) or "9999-99-99 99:99:99"
    try:
        numeric = int(aid)
    except (TypeError, ValueError):
        numeric = 0
    return hint, numeric


def _add_reason(reasons: dict[str, list[str]], aid: str, reason: str) -> None:
    bucket = reasons.setdefault(aid, [])
    if reason not in bucket:
        bucket.append(reason)


def _normalize_pending(entry: dict[str, Any]) -> None:
    entry.setdefault("datasets", {})
    if not isinstance(entry["datasets"], dict):
        entry["datasets"] = {}
    entry.setdefault("history", [])
    if not isinstance(entry["history"], list):
        entry["history"] = []
    pending = entry.setdefault("pending", {})
    if not isinstance(pending, dict):
        pending = {}
        entry["pending"] = pending
    complete = entry.get("status") == "complete"
    if "archive" not in pending:
        archive = entry.get("archive")
        archive_ok = (
            isinstance(archive, dict)
            and archive.get("status") == "ok"
            and archive.get("zip_crc_passed") is True
            and archive.get("all_fit_integrity_passed") is True
        )
        pending["archive"] = not archive_ok and not complete
    if "datasets" not in pending or not isinstance(pending["datasets"], list):
        pending["datasets"] = [] if complete else [n for n in DATASETS if n not in entry["datasets"]]
    else:
        requested = {n for n in pending["datasets"] if n in DATASETS}
        if complete:
            pending["datasets"] = sorted(requested, key=DATASETS.index)
        else:
            pending["datasets"] = [
                n for n in DATASETS if n in requested or n not in entry["datasets"]
            ]
    if "analysis_markdown" not in pending:
        pending["analysis_markdown"] = not complete
    else:
        pending["analysis_markdown"] = bool(pending["analysis_markdown"])
    if complete:
        pending["archive"] = bool(pending["archive"])


def _ensure_activity_entry(
    manifest: dict[str, Any],
    aid: str,
    reasons: list[str],
    record: dict[str, Any] | None,
    now_iso: str,
) -> dict[str, Any]:
    refresh_needed = any(reason in REFRESH_REASONS for reason in reasons)
    entry = manifest["activities"].get(aid)
    if entry is None:
        origin = reasons[0] if reasons else "pending_gap_retry"
        entry = {
            "activity_id": aid,
            "origin": origin,
            "created_at_local": now_iso,
            "status": "pending",
            "list_record": _compact_list_record(record) if record else {"id": int(aid)},
            "pending": {
                "archive": True,
                "datasets": list(DATASETS),
                "analysis_markdown": True,
            },
            "archive": None,
            "datasets": {},
            "analysis_path": None,
            "markdown_path": None,
            "history": [],
            "last_errors": [],
            "reasons": list(dict.fromkeys(reasons)),
            "last_attempt_at_local": None,
            "last_finalized_at_local": None,
        }
        manifest["activities"][aid] = entry
        return entry

    if not isinstance(entry, dict):
        raise SyncError("invalid_incremental_manifest", "增量清单活动条目无效")
    if record:
        entry["list_record"] = _compact_list_record(record)
    old_reasons = entry.get("reasons") if isinstance(entry.get("reasons"), list) else []
    entry["reasons"] = list(dict.fromkeys(old_reasons + reasons))
    if refresh_needed:
        was_complete = entry.get("status") == "complete"
        entry["pending"] = {
            "archive": True,
            "datasets": list(DATASETS),
            "analysis_markdown": True,
        }
        entry["status"] = "pending"
        entry["derived"] = None
        if was_complete:
            entry["history"].append(
                {
                    "observed_at_local": now_iso,
                    "kind": "refresh_requested",
                    "reasons": list(dict.fromkeys(reasons)),
                }
            )
    else:
        _normalize_pending(entry)
    return entry


def _discover(
    garmin: Any,
    manifest: dict[str, Any],
    recorded_ids: set[str],
    *,
    page_size: int,
    max_pages: int,
    refresh_ids: list[str],
    now_iso: str,
) -> dict[str, Any]:
    known_before = set(recorded_ids) | set(manifest.get("observed", {}))
    prior_activity_ids = set(manifest.get("activities", {}))
    candidate_reasons: dict[str, list[str]] = {}
    records_by_id: dict[str, dict[str, Any]] = {}
    new_ids: list[str] = []
    changed_ids: list[str] = []
    scanned_ids: list[str] = []
    warnings: list[str] = []
    pages_fetched = 0
    list_calls = 0

    checkpoint_in = manifest.get("scan", {}).get("checkpoint")
    checkpoint: dict[str, Any] | None = None
    if isinstance(checkpoint_in, dict):
        offset = checkpoint_in.get("offset")
        if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0:
            checkpoint = {
                "offset": offset,
                "prev_top_ids": [
                    x for x in (checkpoint_in.get("prev_top_ids") or []) if isinstance(x, str)
                ],
                "page_size": page_size,
            }
    resume_used = checkpoint is not None
    resume_only_done = False

    def fetch(offset: int) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        nonlocal pages_fetched, list_calls
        items, raw_count = _fetch_page(garmin, offset, page_size)
        pages_fetched += 1
        list_calls += 1
        return items, raw_count

    def scan_page(
        items: list[tuple[str, dict[str, Any]]], offset: int
    ) -> tuple[list[str], bool]:
        page_ids: list[str] = []
        actionable = False
        for aid, record in items:
            if aid in page_ids:
                continue
            page_ids.append(aid)
            records_by_id[aid] = record
            if aid not in scanned_ids:
                scanned_ids.append(aid)
            fingerprint = _list_fingerprint(record)
            observed = manifest["observed"].get(aid)
            summary = _compact_list_record(record)
            if observed is None:
                origin = "existing_state" if aid in recorded_ids else "incremental_sync"
                manifest["observed"][aid] = {
                    "first_seen_at_local": now_iso,
                    "last_seen_at_local": now_iso,
                    "origin": origin,
                    "fingerprint": fingerprint,
                    "list_summary": summary,
                }
                if aid not in recorded_ids:
                    _add_reason(candidate_reasons, aid, "new")
                    if aid not in new_ids:
                        new_ids.append(aid)
                    actionable = True
            else:
                if not isinstance(observed, dict):
                    raise SyncError("invalid_incremental_manifest", "增量清单观察记录无效")
                old_fingerprint = observed.get("fingerprint")
                observed["last_seen_at_local"] = now_iso
                observed["list_summary"] = summary
                if old_fingerprint != fingerprint:
                    observed["previous_fingerprint"] = old_fingerprint
                    observed["last_changed_at_local"] = now_iso
                    observed["fingerprint"] = fingerprint
                    _add_reason(candidate_reasons, aid, "list_record_changed")
                    if aid not in changed_ids:
                        changed_ids.append(aid)
                    actionable = True
                elif aid not in manifest["activities"] and aid not in recorded_ids:
                    # Recover a previously observed ID whose activity entry is
                    # missing (for example after an interrupted manifest update).
                    _add_reason(candidate_reasons, aid, "recover_missing_entry")
                    actionable = True
        return page_ids, actionable

    def is_stable_page(page_ids: list[str], actionable: bool) -> bool:
        return (
            bool(page_ids)
            and not actionable
            and all(aid in known_before for aid in page_ids)
            and all(
                (aid in manifest["observed"])
                and manifest["observed"][aid].get("fingerprint")
                == _list_fingerprint(records_by_id[aid])
                for aid in page_ids
            )
        )

    def fresh_scan(
        budget: int, preloaded: tuple[list[tuple[str, dict[str, Any]]], int] | None = None
    ) -> dict[str, Any] | None:
        offset = 0
        consumed = 0
        first_ids: list[str] = []
        pending_page: tuple[list[tuple[str, dict[str, Any]]], int] | None = preloaded
        while consumed < budget:
            if pending_page is None:
                items, raw_count = fetch(offset)
            else:
                items, raw_count = pending_page
                pending_page = None
            consumed += 1
            page_ids, actionable = scan_page(items, offset)
            if offset == 0:
                first_ids = page_ids
            if raw_count == 0:
                return None
            if is_stable_page(page_ids, actionable):
                return None
            next_offset = offset + raw_count
            if raw_count < page_size:
                return None
            offset = next_offset
        return {
            "offset": offset,
            "prev_top_ids": first_ids,
            "page_size": page_size,
        }

    if resume_used and max_pages == 1:
        # No budget for the newest page plus a resume page.  Prioritise
        # draining the saved backlog; the next run starts from the top again.
        offset = checkpoint["offset"]
        items, raw_count = fetch(offset)
        page_ids, actionable = scan_page(items, offset)
        resume_only_done = True
        if raw_count == 0 or raw_count < page_size or is_stable_page(page_ids, actionable):
            checkpoint_out = None
        else:
            checkpoint_out = {
                "offset": offset + raw_count,
                "prev_top_ids": list(checkpoint["prev_top_ids"]),
                "page_size": page_size,
            }
        checkpoint = checkpoint_out
    elif resume_used and checkpoint is not None:
        # Fetch the newest page and locate the previous top anchor so newly
        # inserted activities shift the saved offset correctly.
        items0, raw0 = fetch(0)
        ids0: list[str] = []
        for aid, _ in items0:
            if aid not in ids0:
                ids0.append(aid)
        old_top = checkpoint["prev_top_ids"]
        shift: int | None = None
        if not old_top:
            shift = 0
        else:
            for index, aid in enumerate(ids0):
                if aid in old_top:
                    shift = index
                    break
        if shift is None:
            # More than one full page of new activities appeared at the top;
            # restart a contiguous scan from the newest page instead of
            # guessing an offset that could skip records.
            warnings.append("checkpoint_anchor_not_found_restart_contiguous_scan")
            checkpoint = None
            checkpoint = fresh_scan(max_pages, preloaded=(items0, raw0))
        else:
            scan_page(items0, 0)
            offset = checkpoint["offset"] + shift
            remaining = max_pages - 1
            resume_done = False
            while remaining > 0:
                items, raw_count = fetch(offset)
                page_ids, actionable = scan_page(items, offset)
                if raw_count == 0:
                    resume_done = True
                    break
                if is_stable_page(page_ids, actionable):
                    resume_done = True
                    break
                next_offset = offset + raw_count
                if raw_count < page_size:
                    resume_done = True
                    break
                offset = next_offset
                remaining -= 1
            if resume_done:
                checkpoint = None
            else:
                checkpoint = {
                    "offset": offset,
                    "prev_top_ids": ids0,
                    "page_size": page_size,
                }
    elif not resume_only_done:
        checkpoint = fresh_scan(max_pages)

    manifest.setdefault("scan", {})
    manifest["scan"]["checkpoint"] = checkpoint

    # Create/refresh entries for newly scanned candidates.
    for aid, reasons in list(candidate_reasons.items()):
        record = records_by_id.get(aid)
        if record is None:
            record = manifest["observed"].get(aid, {}).get("list_summary")
        _ensure_activity_entry(manifest, aid, reasons, record, now_iso)

    # Carry over unresolved entries from earlier runs.
    for aid in sorted(prior_activity_ids):
        entry = manifest["activities"].get(aid)
        if not isinstance(entry, dict):
            raise SyncError("invalid_incremental_manifest", "增量清单活动条目无效")
        _normalize_pending(entry)
        pending = entry["pending"]
        unresolved = (
            entry.get("status") != "complete"
            or bool(pending.get("archive"))
            or bool(pending.get("datasets"))
            or bool(pending.get("analysis_markdown"))
        )
        if unresolved:
            if not candidate_reasons.get(aid):
                _add_reason(candidate_reasons, aid, "pending_gap_retry")
                _normalize_pending(entry)

    # Explicit refresh IDs are bounded and do not require list membership.
    for aid in refresh_ids:
        record = records_by_id.get(aid)
        if record is None:
            observed = manifest["observed"].get(aid)
            record = observed.get("list_summary") if isinstance(observed, dict) else {"id": int(aid)}
        if not isinstance(record, dict):
            record = {"id": int(aid)}
        _add_reason(candidate_reasons, aid, "refresh_requested")
        _ensure_activity_entry(manifest, aid, ["refresh_requested"], record, now_iso)

    scan_summary = {
        "ran_at_local": now_iso,
        "pages_fetched": pages_fetched,
        "list_calls": list_calls,
        "page_size": page_size,
        "max_pages": max_pages,
        "scanned_ids": list(scanned_ids),
        "new_ids": list(new_ids),
        "changed_ids": list(changed_ids),
        "resume_used": resume_used,
        "checkpoint": checkpoint,
        "warnings": list(warnings),
    }
    manifest["scan"]["last_scan"] = scan_summary
    return {
        "scan": scan_summary,
        "candidate_reasons": candidate_reasons,
        "prior_activity_ids": prior_activity_ids,
        "warnings": warnings,
    }


def _apply_confirmations(
    manifest: dict[str, Any],
    shoe_confirmations: dict[str, str],
    candidate_reasons: dict[str, list[str]],
    now_iso: str,
) -> None:
    for aid, label in shoe_confirmations.items():
        entry = manifest["activities"].get(aid)
        if not isinstance(entry, dict):
            raise SyncError(
                "unknown_activity_for_shoe_confirmation",
                f"活动 {aid} 不在本次扫描/增量清单中，无法确认穿鞋",
            )
        current = manifest.setdefault("shoe_confirmations", {}).get(aid)
        old_label = current.get("label") if isinstance(current, dict) else None
        if old_label == label:
            continue
        history = (
            list(current.get("history", []))
            if isinstance(current, dict) and isinstance(current.get("history"), list)
            else []
        )
        history.append(
            {
                "label": label,
                "recorded_at_local": now_iso,
                "source": "explicit_tool_argument",
            }
        )
        manifest["shoe_confirmations"][aid] = {
            "label": label,
            "confirmed_at_local": now_iso,
            "source": "explicit_tool_argument",
            "history": history,
        }
        pending = entry.setdefault("pending", {})
        if not isinstance(pending, dict):
            pending = {}
            entry["pending"] = pending
        pending["analysis_markdown"] = True
        _add_reason(candidate_reasons, aid, "shoe_confirmation_changed")


# ---------------------------------------------------------------------------
# Archive and dataset verification / processing


def _decode_fit_integrity(data: bytes) -> bool:
    try:
        return bool(Decoder(Stream.from_byte_array(bytearray(data))).check_integrity())
    except Exception:
        return False


def _verify_archive_report(report: Any, root: Path) -> bool:
    if not isinstance(report, dict):
        return False
    if (
        report.get("status") != "ok"
        or report.get("zip_crc_passed") is not True
        or report.get("all_fit_integrity_passed") is not True
    ):
        return False
    if _safe_existing_file(report.get("audit_path"), root) is None:
        return False
    members = report.get("members")
    if not isinstance(members, list) or not members:
        return False
    fits = [
        member
        for member in members
        if isinstance(member, dict) and str(member.get("name", "")).lower().endswith(".fit")
    ]
    if not fits:
        return False
    for member in members:
        if not isinstance(member, dict):
            return False
        is_fit = str(member.get("name", "")).lower().endswith(".fit")
        if not is_fit:
            continue
        if member.get("fit_integrity") is not True:
            return False
        saved = _safe_existing_file(member.get("saved_path"), root)
        if saved is None:
            return False
        try:
            data = saved.read_bytes()
        except OSError:
            return False
        if sha(data) != member.get("sha256") or len(data) != member.get("bytes"):
            return False
        if not _decode_fit_integrity(data):
            return False

    zip_path = report.get("zip_path")
    if zip_path:
        saved_zip = _safe_existing_file(zip_path, root)
        if saved_zip is None:
            return False
        try:
            payload = saved_zip.read_bytes()
        except OSError:
            return False
        if sha(payload) != report.get("received_sha256") or len(payload) != report.get("received_bytes"):
            return False
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                if archive.testzip() is not None:
                    return False
                infos = archive.infolist()
                files = [(info, archive.read(info)) for info in infos if not info.is_dir()]
                if len(files) != len(members):
                    return False
                for (info, data), member in zip(files, members):
                    if info.filename != member.get("name"):
                        return False
                    if len(data) != member.get("bytes") or sha(data) != member.get("sha256"):
                        return False
                    if f"{info.CRC:08x}" != member.get("crc32"):
                        return False
        except Exception:
            return False
    else:
        retained = _safe_existing_file(report.get("retained_content"), root)
        if retained is None:
            return False
        try:
            if sha(retained.read_bytes()) != fits[0].get("sha256"):
                return False
        except OSError:
            return False
    return True


def _verify_archive(entry: dict[str, Any], root: Path) -> bool:
    return _verify_archive_report(entry.get("archive"), root)


def _verify_dataset(entry: dict[str, Any], name: str, root: Path) -> bool:
    record = entry.get("datasets", {}).get(name)
    if not isinstance(record, dict):
        return False
    saved = _safe_existing_file(record.get("path"), root)
    if saved is None:
        return False
    try:
        data = saved.read_bytes()
    except OSError:
        return False
    return sha(data) == record.get("sha256") and len(data) == record.get("bytes")


def _call_dataset(garmin: Any, aid: str, name: str) -> Any:
    method, kwargs = DATASET_METHODS[name]
    function = getattr(garmin, method, None)
    if not callable(function):
        raise SyncError("dataset_method_unavailable", f"客户端缺少 {method}")
    return function(aid, **kwargs) if kwargs else function(aid)


def _store_dataset(
    root: Path, aid: str, name: str, value: Any, now_iso: str
) -> dict[str, Any]:
    _reject_credentials(value)
    data = _raw_json_bytes(value)
    digest = sha(data)
    target = root / RAW_REL / aid / f"{name}-{digest}.json"
    saved, action = store(target, data, root)
    verified = _safe_existing_file(saved, root)
    if verified is None or sha(verified.read_bytes()) != digest:
        raise SyncError("stored_file_verification_failed", "保存后的原始数据未通过哈希复核")
    return {
        "status": "saved",
        "path": str(saved),
        "relative_path": str(saved.relative_to(root.resolve())),
        "sha256": digest,
        "bytes": len(data),
        "action": action,
        "empty": value == {} or value == [],
        "captured_at_local": now_iso,
    }


def _archive_fingerprint(report: Any) -> Any:
    if not isinstance(report, dict):
        return None
    return {
        "received_sha256": report.get("received_sha256"),
        "members": [
            (m.get("name"), m.get("sha256"))
            for m in (report.get("members") or [])
            if isinstance(m, dict)
        ],
    }


def _process_activity(
    garmin: Any,
    manifest: dict[str, Any],
    aid: str,
    root: Path,
    now_iso: str,
) -> tuple[bool, str | None]:
    entry = manifest["activities"][aid]
    _normalize_pending(entry)
    pending = entry["pending"]
    entry["last_attempt_at_local"] = now_iso
    errors: list[dict[str, Any]] = []
    stop_batch = False
    stop_type: str | None = None
    changes: dict[str, Any] = {"archive_changed": False, "datasets": {}}
    had_previous = bool(entry.get("archive")) or bool(entry.get("datasets"))

    if not pending.get("archive") and not _verify_archive(entry, root):
        pending["archive"] = True
    if pending.get("archive"):
        try:
            from garminconnect import Garmin

            raw = garmin.download_activity(
                aid, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
            )
            if not raw:
                errors.append({"stage": "archive", "error_type": "no_data_returned"})
            else:
                report = archive_original(int(aid), bytes(raw), root)
                if report.get("status") != "ok":
                    entry["last_archive_failure"] = {
                        "status": "rejected",
                        "error_type": report.get("error_type") or "archive_rejected",
                        "audit_path": report.get("audit_path"),
                        "quarantine_path": report.get("quarantine_path"),
                    }
                    errors.append({"stage": "archive", "error_type": "archive_rejected"})
                elif not _verify_archive_report(report, root):
                    errors.append(
                        {"stage": "archive", "error_type": "archive_verification_failed"}
                    )
                else:
                    old = entry.get("archive")
                    became_different = _archive_fingerprint(old) != _archive_fingerprint(report)
                    if old and became_different:
                        changes["archive_changed"] = True
                        changes["archive_old_sha256"] = old.get("received_sha256")
                        changes["archive_new_sha256"] = report.get("received_sha256")
                    entry["archive"] = report
                    entry["last_archive_failure"] = None
                    pending["archive"] = False
        except Exception as exc:
            info = _classify_error(exc)
            errors.append({"stage": "archive", **info})
            if info["error_type"] in STOP_ERROR_TYPES:
                stop_batch = True
                stop_type = info["error_type"]

    ds_pending = {name for name in pending.get("datasets", []) if name in DATASETS}
    for name in DATASETS:
        if name in ds_pending:
            continue
        if not _verify_dataset(entry, name, root):
            ds_pending.add(name)

    for name in DATASETS:
        if stop_batch:
            break
        if name not in ds_pending:
            continue
        try:
            value = _call_dataset(garmin, aid, name)
            if value is None:
                errors.append({"stage": f"dataset:{name}", "error_type": "no_data_returned"})
                continue
            record = _store_dataset(root, aid, name, value, now_iso)
            old = entry["datasets"].get(name)
            if isinstance(old, dict) and old.get("sha256") and old.get("sha256") != record["sha256"]:
                changes["datasets"][name] = {
                    "old_sha256": old["sha256"],
                    "new_sha256": record["sha256"],
                }
            entry["datasets"][name] = record
            ds_pending.discard(name)
        except Exception as exc:
            info = _classify_error(exc)
            errors.append({"stage": f"dataset:{name}", **info})
            if info["error_type"] in STOP_ERROR_TYPES:
                stop_batch = True
                stop_type = info["error_type"]

    pending["datasets"] = [name for name in DATASETS if name in ds_pending or name not in entry["datasets"]]

    if changes["archive_changed"] or changes["datasets"]:
        entry["derived"] = None
        if had_previous:
            entry["history"].append(
                {
                    "observed_at_local": now_iso,
                    "kind": "refresh_observed",
                    "archive_changed": changes["archive_changed"],
                    "archive_old_sha256": changes.get("archive_old_sha256"),
                    "archive_new_sha256": changes.get("archive_new_sha256"),
                    "dataset_changes": changes["datasets"],
                }
            )

    entry["last_errors"] = errors
    if pending["archive"] or pending["datasets"]:
        entry["status"] = "partial" if (entry.get("archive") or entry.get("datasets")) else "pending"
    else:
        if errors:
            entry["status"] = "partial"
        elif pending.get("analysis_markdown"):
            entry["status"] = "pending"
        else:
            entry["status"] = "complete"
    return stop_batch, stop_type


# ---------------------------------------------------------------------------
# FIT + raw dataset derivation, trends, flags, shoes and markdown


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _first_number(*values: Any) -> int | float | None:
    for value in values:
        number = _number(value)
        if number is not None:
            return number
    return None


def _first_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _local_datetime_text(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, str):
        text = value.strip().replace("T", " ")
        if len(text) >= 19 and re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", text):
            return text[:19]
    return None


def _read_dataset_json(entry: dict[str, Any], name: str, root: Path) -> Any:
    record = entry.get("datasets", {}).get(name)
    if not isinstance(record, dict):
        raise SyncError("missing_dataset", f"缺少原始数据 {name}")
    saved = _safe_existing_file(record.get("path"), root)
    if saved is None:
        raise SyncError("missing_dataset_file", f"原始数据文件丢失: {name}")
    data = saved.read_bytes()
    if sha(data) != record.get("sha256"):
        raise SyncError("dataset_hash_mismatch", f"原始数据哈希不匹配: {name}")
    try:
        return json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise SyncError("invalid_dataset_json", f"原始数据 JSON 无法解析: {name}") from exc


def _read_fit_from_archive(entry: dict[str, Any], root: Path) -> tuple[bytes, dict[str, Any]]:
    archive = entry.get("archive")
    if not isinstance(archive, dict) or archive.get("status") != "ok":
        raise SyncError("archive_missing", "缺少已验证的原始 FIT/ZIP")
    members = archive.get("members")
    if not isinstance(members, list):
        raise SyncError("archive_missing", "原始包成员列表缺失")
    fit_member = next(
        (
            member
            for member in members
            if isinstance(member, dict)
            and str(member.get("name", "")).lower().endswith(".fit")
        ),
        None,
    )
    if fit_member is None:
        raise SyncError("fit_missing", "原始包没有 FIT 成员")
    saved = _safe_existing_file(fit_member.get("saved_path"), root)
    if saved is None:
        raise SyncError("fit_missing", "原始 FIT 文件丢失")
    data = saved.read_bytes()
    if sha(data) != fit_member.get("sha256"):
        raise SyncError("fit_hash_mismatch", "原始 FIT 哈希不匹配")
    if not _decode_fit_integrity(data):
        raise SyncError("fit_integrity_failed", "FIT SDK 完整性校验失败")
    return data, fit_member


def _deep_find_value(value: Any, names: set[str], depth: int = 2) -> Any:
    if depth < 0:
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in names and item is not None:
                return item
        for item in value.values():
            if isinstance(item, dict):
                found = _deep_find_value(item, names, depth - 1)
                if found is not None:
                    return found
    return None


def _normalize_lap_api(lap: dict[str, Any], index: int) -> dict[str, Any]:
    distance = _first_number(lap.get("distance"))
    duration = _first_number(lap.get("duration"), lap.get("movingDuration"))
    elapsed = _first_number(lap.get("elapsedDuration"), duration)
    pace = (
        round(duration / (distance / 1000.0), 3)
        if duration is not None and distance is not None and distance > 0
        else None
    )
    return {
        "index": index,
        "distance_m": distance,
        "timer_s": duration,
        "elapsed_s": elapsed,
        "pace_s_per_km": pace,
        "avg_hr_bpm": _first_number(lap.get("averageHR")),
        "max_hr_bpm": _first_number(lap.get("maxHR")),
        "avg_cadence": _first_number(lap.get("averageRunCadence")),
        "avg_power_w": _first_number(lap.get("averagePower")),
        "elevation_gain_m": _first_number(lap.get("elevationGain")),
        "elevation_loss_m": _first_number(lap.get("elevationLoss")),
        "intensity_type": lap.get("intensityType"),
    }


def _normalize_lap_fit(lap: dict[str, Any], index: int) -> dict[str, Any]:
    distance = _first_number(lap.get("total_distance"))
    duration = _first_number(lap.get("total_timer_time"))
    elapsed = _first_number(lap.get("total_elapsed_time"), duration)
    pace = (
        round(duration / (distance / 1000.0), 3)
        if duration is not None and distance is not None and distance > 0
        else None
    )
    return {
        "index": index,
        "distance_m": distance,
        "timer_s": duration,
        "elapsed_s": elapsed,
        "pace_s_per_km": pace,
        "avg_hr_bpm": _first_number(lap.get("avg_heart_rate")),
        "max_hr_bpm": _first_number(lap.get("max_heart_rate")),
        "avg_cadence": _first_number(
            lap.get("avg_running_cadence"), lap.get("avg_cadence"), lap.get("cadence")
        ),
        "avg_power_w": _first_number(lap.get("avg_power")),
        "elevation_gain_m": _first_number(lap.get("total_ascent")),
        "elevation_loss_m": _first_number(lap.get("total_descent")),
        "intensity_type": None,
    }


def _extract_gear(raw: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        source_items = raw
    elif isinstance(raw, dict):
        source_items = []
        for key in ("gearList", "gear", "items", "gearDTOs"):
            if isinstance(raw.get(key), list):
                source_items = raw[key]
                break
        if not source_items and raw:
            source_items = [raw]
    else:
        source_items = []
    labels: list[str] = []
    search_names: list[str] = []
    for item in source_items:
        if not isinstance(item, dict):
            continue
        display = _first_text(item.get("displayName"))
        custom = _first_text(item.get("customMakeModel"))
        make = _first_text(item.get("gearMakeName"))
        model = _first_text(item.get("gearModelName"))
        if make and make.lower() == "unknown":
            make = None
        if model and model.lower() == "unknown shoes":
            model = None
        gear_pk = item.get("gearPk")
        label = display or custom or " ".join(x for x in (make, model) if x) or (
            f"gear-{gear_pk}" if gear_pk is not None else "unnamed-gear"
        )
        if label not in labels:
            labels.append(label)
        for candidate in (display, custom, make, model):
            if candidate and candidate not in search_names:
                search_names.append(candidate)
        items.append(
            {
                "label": label,
                "type": _first_text(item.get("gearTypeName")),
                "status": _first_text(item.get("gearStatusName")),
                "gear_pk": gear_pk if isinstance(gear_pk, (int, str)) else None,
                "uuid": _first_text(item.get("uuid")),
                "custom_make_model": custom,
            }
        )
    return {
        "associated_gear": labels,
        "search_names": search_names,
        "items": items,
        "raw_empty": not bool(source_items),
    }


def _extract_weather(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {
            "available": False,
            "temp_f": None,
            "temp_c": None,
            "humidity_pct": None,
            "wind_speed_raw": None,
            "wind_direction": None,
            "issue_date_raw": None,
            "station": None,
            "description": None,
        }
    temp_f = _first_number(raw.get("temp"))
    temp_c = round((temp_f - 32.0) * 5.0 / 9.0, 1) if temp_f is not None else None
    station_dto = raw.get("weatherStationDTO")
    type_dto = raw.get("weatherTypeDTO")
    return {
        "available": True,
        "temp_f": temp_f,
        "temp_c": temp_c,
        "humidity_pct": _first_number(raw.get("relativeHumidity")),
        "wind_speed_raw": _first_number(raw.get("windSpeed")),
        "wind_direction": _first_text(
            raw.get("windDirectionCompassPoint"),
            str(raw.get("windDirection")) if raw.get("windDirection") is not None else None,
        ),
        "issue_date_raw": _first_text(raw.get("issueDate")),
        "station": _first_text(station_dto.get("name")) if isinstance(station_dto, dict) else None,
        "description": _first_text(type_dto.get("desc")) if isinstance(type_dto, dict) else None,
    }


def _derive_base(entry: dict[str, Any], root: Path) -> dict[str, Any]:
    summary_raw = _read_dataset_json(entry, "summary", root)
    splits_raw = _read_dataset_json(entry, "splits", root)
    weather_raw = _read_dataset_json(entry, "weather", root)
    gear_raw = _read_dataset_json(entry, "gear", root)
    if not isinstance(summary_raw, dict):
        summary_raw = {}
    dto = summary_raw.get("summaryDTO") if isinstance(summary_raw.get("summaryDTO"), dict) else {}
    list_record = entry.get("list_record") if isinstance(entry.get("list_record"), dict) else {}

    fit_bytes, fit_member = _read_fit_from_archive(entry, root)
    messages, decode_errors = Decoder(
        Stream.from_byte_array(bytearray(fit_bytes))
    ).read()
    if decode_errors:
        raise SyncError("fit_decode_failed", "FIT SDK 解码返回错误")
    session_messages = messages.get("session_mesgs") or []
    if not session_messages:
        raise SyncError("fit_session_missing", "FIT 缺少 session 消息")
    session = session_messages[0]
    fit_laps_raw = messages.get("lap_mesgs") or []
    fit_records_raw = messages.get("record_mesgs") or []

    fit_distance = _first_number(session.get("total_distance"))
    fit_timer = _first_number(session.get("total_timer_time"))
    fit_elapsed = _first_number(session.get("total_elapsed_time"))
    fit_lap_distance_sum = sum(
        _first_number(lap.get("total_distance")) or 0 for lap in fit_laps_raw
    )
    fit_lap_timer_sum = sum(
        _first_number(lap.get("total_timer_time")) or 0 for lap in fit_laps_raw
    )
    fit_start_local = _local_datetime_text(session.get("start_time"))
    fit_summary = {
        "start_time_local": fit_start_local,
        "total_distance_m": fit_distance,
        "total_timer_time_s": fit_timer,
        "total_elapsed_time_s": fit_elapsed,
        "avg_hr_bpm": _first_number(session.get("avg_heart_rate")),
        "max_hr_bpm": _first_number(session.get("max_heart_rate")),
        "avg_speed_mps": _first_number(
            session.get("enhanced_avg_speed"), session.get("avg_speed")
        ),
        "total_ascent_m": _first_number(session.get("total_ascent")),
        "total_descent_m": _first_number(session.get("total_descent")),
        "sport": _first_text(session.get("sport")),
        "sub_sport": _first_text(session.get("sub_sport")),
        "num_laps": _number(session.get("num_laps")),
        "lap_count": len(fit_laps_raw),
        "record_count": len(fit_records_raw),
        "lap_distance_sum_m": round(float(fit_lap_distance_sum), 3),
        "lap_timer_sum_s": round(float(fit_lap_timer_sum), 3),
        "fit_lap_distance_delta_m": (
            round(abs(float(fit_lap_distance_sum) - float(fit_distance)), 3)
            if fit_distance is not None and fit_laps_raw
            else None
        ),
        "fit_lap_timer_delta_s": (
            round(abs(float(fit_lap_timer_sum) - float(fit_timer)), 3)
            if fit_timer is not None and fit_laps_raw
            else None
        ),
        "fit_member_name": fit_member.get("name"),
        "fit_member_sha256": fit_member.get("sha256"),
    }

    activity_type_dto = (
        summary_raw.get("activityTypeDTO")
        if isinstance(summary_raw.get("activityTypeDTO"), dict)
        else {}
    )
    event_type_dto = (
        summary_raw.get("eventTypeDTO")
        if isinstance(summary_raw.get("eventTypeDTO"), dict)
        else {}
    )
    start_local = (
        _local_datetime_text(dto.get("startTimeLocal"))
        or fit_start_local
        or _record_start_hint(list_record)
        or None
    )
    date_local = start_local[:10] if start_local else "unknown-date"

    distance = _first_number(
        dto.get("distance"),
        fit_distance,
        list_record.get("distance"),
        list_record.get("distance_meters"),
    )
    duration = _first_number(
        dto.get("duration"),
        fit_timer,
        list_record.get("duration"),
        list_record.get("duration_seconds"),
    )
    moving_duration = _first_number(dto.get("movingDuration"), duration)
    elapsed_duration = _first_number(dto.get("elapsedDuration"), fit_elapsed, duration)
    pace = (
        round(float(duration) / (float(distance) / 1000.0), 3)
        if duration is not None and distance is not None and distance > 0
        else None
    )
    rpe_raw = _deep_find_value(
        summary_raw,
        {"rpe", "perceivedeffort", "perceivedexertion", "perceived_exertion"},
    )
    feel_raw = _deep_find_value(
        summary_raw,
        {"feel", "feeling", "feeltype", "feelingtype", "selfevaluation"},
    )
    summary = {
        "activity_name": _first_text(
            summary_raw.get("activityName"),
            list_record.get("activityName"),
            list_record.get("name"),
        ),
        "activity_type": _first_text(
            activity_type_dto.get("typeKey"),
            list_record.get("type") if isinstance(list_record.get("type"), str) else None,
            fit_summary.get("sport"),
        ),
        "event_type": _first_text(event_type_dto.get("typeKey"), list_record.get("eventType") if isinstance(list_record.get("eventType"), str) else None),
        "location_name": _first_text(summary_raw.get("locationName"), list_record.get("locationName")),
        "start_time_local": start_local,
        "date_local": date_local,
        "distance_m": distance,
        "duration_s": duration,
        "moving_duration_s": moving_duration,
        "elapsed_duration_s": elapsed_duration,
        "avg_pace_s_per_km": pace,
        "avg_hr_bpm": _first_number(
            dto.get("averageHR"), fit_summary.get("avg_hr_bpm"), list_record.get("averageHR"), list_record.get("avg_hr_bpm")
        ),
        "max_hr_bpm": _first_number(
            dto.get("maxHR"), fit_summary.get("max_hr_bpm"), list_record.get("maxHR"), list_record.get("max_hr_bpm")
        ),
        "avg_cadence": _first_number(dto.get("averageRunCadence")),
        "avg_power_w": _first_number(dto.get("averagePower")),
        "elevation_gain_m": _first_number(
            dto.get("elevationGain"), fit_summary.get("total_ascent_m"), list_record.get("elevation_gain_meters")
        ),
        "elevation_loss_m": _first_number(
            dto.get("elevationLoss"), fit_summary.get("total_descent_m"), list_record.get("elevation_loss_meters")
        ),
        "calories": _first_number(dto.get("calories"), list_record.get("calories")),
        "steps": _first_number(dto.get("steps"), list_record.get("steps")),
        "training_effect": _first_number(dto.get("trainingEffect")),
        "anaerobic_training_effect": _first_number(dto.get("anaerobicTrainingEffect")),
        "training_load": _first_number(dto.get("activityTrainingLoad")),
        "raw_rpe": _plain(rpe_raw),
        "raw_feel": _plain(feel_raw),
    }

    api_laps_raw: list[Any] = []
    if isinstance(splits_raw, dict) and isinstance(splits_raw.get("lapDTOs"), list):
        api_laps_raw = splits_raw["lapDTOs"]
    elif isinstance(splits_raw, list):
        api_laps_raw = splits_raw
    api_laps = [
        _normalize_lap_api(lap, index)
        for index, lap in enumerate(api_laps_raw, 1)
        if isinstance(lap, dict)
    ]
    if api_laps:
        laps = api_laps
        laps_source = "api_splits"
    else:
        laps = [
            _normalize_lap_fit(lap, index)
            for index, lap in enumerate(fit_laps_raw, 1)
            if isinstance(lap, dict)
        ]
        laps_source = "fit_laps" if laps else "none"

    api_lap_distance = sum(lap["distance_m"] or 0 for lap in api_laps)
    api_lap_timer = sum(lap["timer_s"] or 0 for lap in api_laps)
    checks = {
        "fit_lap_count": len(fit_laps_raw),
        "fit_record_count": len(fit_records_raw),
        "api_lap_count": len(api_laps),
        "laps_source": laps_source,
        "fit_lap_distance_delta_m": fit_summary["fit_lap_distance_delta_m"],
        "fit_lap_timer_delta_s": fit_summary["fit_lap_timer_delta_s"],
        "api_lap_distance_delta_m": (
            round(abs(api_lap_distance - float(distance)), 3)
            if api_laps and distance is not None
            else None
        ),
        "api_lap_timer_delta_s": (
            round(abs(api_lap_timer - float(duration)), 3)
            if api_laps and duration is not None
            else None
        ),
    }
    empty_datasets = [
        name
        for name in DATASETS
        if isinstance(entry.get("datasets", {}).get(name), dict)
        and entry["datasets"][name].get("empty")
    ]
    return {
        "summary": summary,
        "fit": fit_summary,
        "checks": checks,
        "laps": laps,
        "laps_source": laps_source,
        "weather": _extract_weather(weather_raw),
        "gear": _extract_gear(gear_raw),
        "empty_datasets": empty_datasets,
    }


def _data_signature(entry: dict[str, Any]) -> str:
    archive = entry.get("archive") if isinstance(entry.get("archive"), dict) else {}
    payload = {
        "archive_received_sha256": archive.get("received_sha256"),
        "archive_members": [
            (member.get("name"), member.get("sha256"))
            for member in (archive.get("members") or [])
            if isinstance(member, dict)
        ],
        "datasets": {
            name: (entry.get("datasets", {}).get(name) or {}).get("sha256")
            for name in DATASETS
        },
    }
    return sha(_compact_json(payload).encode("utf-8"))


def _compute_shoes(
    aid: str, manifest: dict[str, Any], derived: dict[str, Any]
) -> dict[str, Any]:
    gear = derived.get("gear") if isinstance(derived.get("gear"), dict) else {}
    associated = list(gear.get("associated_gear") or [])
    search_names = list(gear.get("search_names") or []) + associated
    confirmation = manifest.get("shoe_confirmations", {}).get(aid)
    confirmed = None
    source = None
    if isinstance(confirmation, dict) and isinstance(confirmation.get("label"), str):
        confirmed = confirmation["label"]
        source = confirmation.get("source")

    def normalize(text: str) -> str:
        return re.sub(r"[\s_\-]+", "", text).casefold()

    matches: bool | None = None
    conflict = False
    if confirmed:
        if associated:
            matches = normalize(confirmed) in {normalize(name) for name in search_names if isinstance(name, str)}
            conflict = not matches
        else:
            matches = None
    if confirmed and conflict:
        note = "本人确认鞋款与当前接口关联不一致；保留双方与历史，不自动覆盖。"
    elif confirmed and matches:
        note = "本人确认鞋款与当前接口关联名称一致；仍以本人确认作为实穿依据。"
    elif confirmed:
        note = "已由本人确认实穿；接口没有可核对的关联装备。"
    else:
        note = "实际穿鞋尚未由本人确认；接口关联装备不作为实穿依据，不计入真实鞋累计。"
    return {
        "status": "confirmed" if confirmed else "unconfirmed",
        "confirmed": confirmed,
        "confirmation_source": source,
        "associated_gear": associated,
        "gear_items": gear.get("items") or [],
        "matches_associated_gear": matches,
        "conflict": conflict,
        "note": note,
    }


def _parse_local_date(value: Any) -> date | None:
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _sum_metric(summaries: list[dict[str, Any]], key: str) -> float:
    total = 0.0
    for summary in summaries:
        value = _number(summary.get(key))
        if value is not None:
            total += float(value)
    return round(total, 3)


def _compute_trends(
    current_summary: dict[str, Any], prior_history: list[dict[str, Any]]
) -> dict[str, Any]:
    previous = prior_history[-1] if prior_history else None
    current_pace = _number(current_summary.get("avg_pace_s_per_km"))
    current_hr = _number(current_summary.get("avg_hr_bpm"))
    current_distance = _number(current_summary.get("distance_m"))
    current_load = _number(current_summary.get("training_load"))

    previous_info = None
    pace_delta = None
    pace_pct = None
    hr_delta = None
    distance_delta = None
    load_delta = None
    if previous:
        prev_summary = previous["summary"]
        prev_pace = _number(prev_summary.get("avg_pace_s_per_km"))
        prev_hr = _number(prev_summary.get("avg_hr_bpm"))
        prev_distance = _number(prev_summary.get("distance_m"))
        prev_load = _number(prev_summary.get("training_load"))
        if current_pace is not None and prev_pace is not None:
            pace_delta = round(float(current_pace) - float(prev_pace), 3)
            if float(prev_pace) > 0:
                pace_pct = round(pace_delta / float(prev_pace) * 100.0, 2)
        if current_hr is not None and prev_hr is not None:
            hr_delta = round(float(current_hr) - float(prev_hr), 2)
        if current_distance is not None and prev_distance is not None:
            distance_delta = round(float(current_distance) - float(prev_distance), 2)
        if current_load is not None and prev_load is not None:
            load_delta = round(float(current_load) - float(prev_load), 2)
        previous_info = {
            "activity_id": previous["activity_id"],
            "date_local": previous["date_local"],
            "start_time_local": prev_summary.get("start_time_local"),
        }

    current_date = _parse_local_date(current_summary.get("date_local"))
    all_items = list(prior_history) + [
        {
            "activity_id": "current",
            "date_local": current_summary.get("date_local"),
            "summary": current_summary,
        }
    ]
    recent_7d: list[dict[str, Any]] = []
    prior_7d: list[dict[str, Any]] = []
    if current_date is not None:
        for item in all_items:
            item_date = _parse_local_date(item.get("date_local"))
            if item_date is None or item_date > current_date:
                continue
            age = (current_date - item_date).days
            if 0 <= age <= 6:
                recent_7d.append(item["summary"])
            elif 7 <= age <= 13:
                prior_7d.append(item["summary"])
    recent_distance = _sum_metric(recent_7d, "distance_m")
    prior_distance = _sum_metric(prior_7d, "distance_m")
    recent_load = _sum_metric(recent_7d, "training_load")
    prior_load = _sum_metric(prior_7d, "training_load")
    rolling_change_pct = (
        round((recent_distance - prior_distance) / prior_distance * 100.0, 2)
        if prior_distance > 0
        else None
    )
    return {
        "previous_activity": previous_info,
        "previous_pace_delta_s_per_km": pace_delta,
        "previous_pace_change_pct": pace_pct,
        "previous_avg_hr_delta_bpm": hr_delta,
        "previous_distance_delta_m": distance_delta,
        "previous_training_load_delta": load_delta,
        "rolling_7d_distance_m": recent_distance,
        "prior_7d_distance_m": prior_distance,
        "rolling_7d_distance_change_pct": rolling_change_pct,
        "rolling_7d_training_load": recent_load,
        "prior_7d_training_load": prior_load,
        "rolling_7d_activities": len(recent_7d),
        "scope_note": "趋势仅基于本增量清单中已完成的记录，不含未同步或手工活动。",
    }


def _compute_flags(
    derived: dict[str, Any],
    shoes: dict[str, Any],
    checks: dict[str, Any],
    summary: dict[str, Any],
    trends: dict[str, Any],
) -> list[dict[str, str]]:
    flags: list[dict[str, str]] = []

    def add(code: str, severity: str, detail: str) -> None:
        flags.append({"code": code, "severity": severity, "detail": detail})

    if shoes["status"] == "confirmed":
        add("shoe_confirmed", "info", f"本人确认实穿：{shoes['confirmed']}")
        if shoes["conflict"]:
            add(
                "shoe_conflict",
                "attention",
                "本人确认鞋款与当前接口关联装备不一致；双方及历史均保留。",
            )
    else:
        add("shoe_unconfirmed", "info", "实际穿鞋未确认；接口关联装备不作为实穿依据。")
    if not shoes.get("associated_gear"):
        add("gear_missing", "info", "接口未返回关联装备；空列表/空对象已按原始值保存。")

    if summary.get("raw_rpe") is None:
        add("raw_rpe_missing", "info", "原始 summary 未提供 RPE，不推断主观用力感。")
    if summary.get("raw_feel") is None:
        add("raw_feel_missing", "info", "原始 summary 未提供感受字段，不推断体感。")

    for name in derived.get("empty_datasets") or []:
        add(f"dataset_empty:{name}", "info", f"原始数据集 {name} 返回空值，已保留原始空结果。")

    weather = derived.get("weather") or {}
    if not weather.get("available"):
        add("weather_missing", "info", "无天气原始字段；保留缺项，不推定天气状况。")
    else:
        temp_c = _number(weather.get("temp_c"))
        if temp_c is not None and temp_c >= 28:
            add(
                "hot_weather_station",
                "attention",
                f"接口附近气象站约 {temp_c}°C，非跑步现场实测；仅作环境背景。",
            )
        humidity = _number(weather.get("humidity_pct"))
        if humidity is not None and humidity >= 80:
            add(
                "high_humidity_station",
                "attention",
                f"接口附近气象站湿度约 {humidity}%，非现场实测；不据此诊断原因。",
            )

    distance = _number(summary.get("distance_m"))
    def lap_mismatch(distance_delta: Any, timer_delta: Any) -> bool:
        try:
            return (distance_delta is not None and float(distance_delta) > 25.0) or (
                timer_delta is not None and float(timer_delta) > 2.0
            )
        except (TypeError, ValueError):
            return False

    if lap_mismatch(
        checks.get("fit_lap_distance_delta_m"), checks.get("fit_lap_timer_delta_s")
    ):
        add(
            "fit_lap_mismatch",
            "attention",
            "FIT lap 合计与 session 距离/计时差值超过 25 m 或 2 s，需核对圈段。",
        )
    if lap_mismatch(
        checks.get("api_lap_distance_delta_m"), checks.get("api_lap_timer_delta_s")
    ):
        add(
            "api_lap_mismatch",
            "attention",
            "API splits 圈合计与 summary 距离/计时差值超过 25 m 或 2 s，需核对圈段。",
        )

    load = _number(summary.get("training_load"))
    if load is not None and float(load) >= 150:
        add("training_load_high", "attention", f"设备训练负荷 {load} ≥ 150（设备估计值）。")
    if distance is not None and float(distance) >= 15000:
        add("long_session", "info", f"本次距离 {round(float(distance) / 1000.0, 2)} km ≥ 15 km。")
    anaerobic = _number(summary.get("anaerobic_training_effect"))
    if anaerobic is not None and float(anaerobic) >= 2.5:
        add(
            "anaerobic_effect_high",
            "info",
            f"设备无氧训练效果 {anaerobic} ≥ 2.5（设备估计值，非医学判断）。",
        )

    pace_pct = trends.get("previous_pace_change_pct")
    if isinstance(pace_pct, (int, float)) and abs(float(pace_pct)) >= 5.0:
        direction = "变慢" if float(pace_pct) > 0 else "变快"
        add(
            "pace_change_vs_previous",
            "info",
            f"计时均配较上一已同步记录{direction} {abs(float(pace_pct))}%。",
        )
    hr_delta = trends.get("previous_avg_hr_delta_bpm")
    if isinstance(hr_delta, (int, float)) and abs(float(hr_delta)) >= 5.0:
        add(
            "avg_hr_change_vs_previous",
            "info",
            f"平均心率较上一已同步记录变化 {hr_delta} bpm。",
        )
    rolling_pct = trends.get("rolling_7d_distance_change_pct")
    if isinstance(rolling_pct, (int, float)):
        if float(rolling_pct) >= 30.0:
            add(
                "rolling_7d_distance_up_30pct",
                "attention",
                f"近 7 日已同步距离较此前 7 日增加 {rolling_pct}%（仅清单范围）。",
            )
        elif float(rolling_pct) <= -30.0:
            add(
                "rolling_7d_distance_down_30pct",
                "info",
                f"近 7 日已同步距离较此前 7 日减少 {abs(float(rolling_pct))}%（仅清单范围）。",
            )
    return sorted(flags, key=lambda item: (item["code"], item["severity"], item["detail"]))


# ---------------------------------------------------------------------------
# Markdown rendering


def _fmt_duration(seconds: Any) -> str:
    value = _number(seconds)
    if value is None:
        return "—"
    total_ms = round(float(value) * 1000.0)
    if total_ms < 0:
        return "—"
    hours, remainder = divmod(total_ms, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    secs = remainder / 1000.0
    if hours:
        return f"{hours}:{minutes:02d}:{secs:06.3f}"
    return f"{minutes}:{secs:06.3f}"


def _fmt_pace(seconds: Any) -> str:
    value = _number(seconds)
    if value is None:
        return "—"
    return _fmt_duration(value)


def _fmt_number(value: Any, digits: int = 1, suffix: str = "") -> str:
    number = _number(value)
    if number is None:
        return "—"
    if isinstance(number, int):
        return f"{number}{suffix}"
    return f"{round(float(number), digits):.{digits}f}{suffix}"


def _md_text(value: Any) -> str:
    if value is None:
        return "—"
    text = str(_plain(value)).replace("\r", " ").replace("\n", " ").strip()
    return text if text else "—"


def _md_cell(value: Any) -> str:
    return _md_text(value).replace("|", "\\|")


def _md_link(label: str, target: Any, base_dir: Path) -> str:
    try:
        relative = os.path.relpath(Path(target), base_dir).replace(os.sep, "/")
    except Exception:
        relative = str(target)
    return f"[{label}](<{relative}>)"


def _render_markdown(
    aid: str,
    entry: dict[str, Any],
    analysis: dict[str, Any],
    analysis_path: str,
    root: Path,
) -> bytes:
    summary = analysis["summary"]
    shoes = analysis["shoes"]
    checks = analysis["checks"]
    weather = analysis["weather"]
    fit = analysis["fit"]
    trends = analysis["trends"]
    flags = analysis["flags"]
    laps = analysis.get("laps") or []
    laps_source = analysis.get("laps_source", "none")
    md_dir = (root / GENERATED_REL / "训练明细").resolve()
    date_local = summary.get("date_local") or "unknown-date"
    lines: list[str] = []
    lines.append(f"# 佳明训练明细｜{date_local}｜{aid}")
    lines.append("")
    lines.append(
        "> 自动生成文件：`sync_garmin_incremental` 仅写入 `garmin connect/增量同步/生成记录/`，"
        "不修改手工月档、比赛复盘、`同步状态.json` 或既有原始 FIT/ZIP/API JSON。"
        "除特别注明外，时间均为 UTC+8。"
    )
    lines.append("")
    lines.append("## 活动摘要")
    lines.append("")
    lines.append(
        f"- 活动 ID：`{aid}`；名称：{_md_text(summary.get('activity_name'))}；"
        f"类型：{_md_text(summary.get('activity_type'))}；事件：{_md_text(summary.get('event_type'))}。"
    )
    lines.append(
        f"- 开始（UTC+8）：{_md_text(summary.get('start_time_local'))}；"
        f"日期：{_md_text(summary.get('date_local'))}；地点：{_md_text(summary.get('location_name'))}。"
    )
    distance_m = _number(summary.get("distance_m"))
    distance_km = f"{float(distance_m) / 1000.0:.5f} km" if distance_m is not None else "—"
    lines.append(
        f"- 距离：{distance_km}；计时：{_fmt_duration(summary.get('duration_s'))}；"
        f"经过：{_fmt_duration(summary.get('elapsed_duration_s'))}；"
        f"计时均配：{_fmt_pace(summary.get('avg_pace_s_per_km'))}/km。"
    )
    lines.append(
        f"- 心率均/最高：{_fmt_number(summary.get('avg_hr_bpm'), 1)}/"
        f"{_fmt_number(summary.get('max_hr_bpm'), 1)} bpm；"
        f"爬升/下降：{_fmt_number(summary.get('elevation_gain_m'), 1)}/"
        f"{_fmt_number(summary.get('elevation_loss_m'), 1)} m；热量：{_fmt_number(summary.get('calories'), 1)}；"
        f"步数：{_fmt_number(summary.get('steps'), 0)}。"
    )
    lines.append(
        f"- 设备训练效果（有氧/无氧）：{_fmt_number(summary.get('training_effect'), 2)}/"
        f"{_fmt_number(summary.get('anaerobic_training_effect'), 2)}；"
        f"训练负荷：{_fmt_number(summary.get('training_load'), 2)}。"
    )
    lines.append(
        f"- 设备原始 RPE：{_md_text(summary.get('raw_rpe')) if summary.get('raw_rpe') is not None else '未提供（原始 null/缺失）'}；"
        f"设备原始感受：{_md_text(summary.get('raw_feel')) if summary.get('raw_feel') is not None else '未提供（原始 null/缺失）'}。"
        "缺失自评不推断体感。"
    )
    lines.append("")
    lines.append("## 实际穿鞋（本人确认与接口关联分开）")
    lines.append("")
    associated = "、".join(f"`{_md_text(name)}`" for name in shoes.get("associated_gear") or []) or "无记录"
    if shoes.get("status") == "confirmed":
        lines.append(
            f"- 实际穿鞋（仅本人确认）：已确认 **{_md_text(shoes.get('confirmed'))}**"
            f"（来源：`{_md_text(shoes.get('confirmation_source'))}`；所有历史确认保留在增量清单）。"
        )
        lines.append(f"- 接口关联装备：{associated}（仅接口关联，不证明实穿）。")
        if shoes.get("conflict"):
            lines.append(
                "- 一致性：与当前接口关联名称 **不一致**；保留双方及历史观察，不覆盖、不据此归因。"
            )
        elif shoes.get("matches_associated_gear"):
            lines.append("- 一致性：与当前接口关联名称一致；仍以本人确认作为实穿依据。")
        else:
            lines.append("- 一致性：接口没有可核对的关联装备。")
    else:
        lines.append("- 实际穿鞋（仅本人确认）：**未确认**；不将接口关联当作实穿。")
        lines.append(
            f"- 接口关联装备：{associated}（仅接口关联，不计算真实鞋累计或鞋款优劣）。"
        )
    lines.append("")
    lines.append("## 圈段")
    lines.append("")
    lines.append(f"圈段来源：`{laps_source}`（API splits 优先，缺失时回退 FIT laps；完整原始字段见下方链接）。")
    lines.append("")
    if laps:
        lines.append(
            "| 圈 | 距离 m | 计时 | 经过 | 配速 /km | 心率均/最高 bpm | 步频（单侧） | 功率 W | 爬升/下降 m |"
        )
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for lap in laps:
            hr = (
                f"{_fmt_number(lap.get('avg_hr_bpm'), 1)}/{_fmt_number(lap.get('max_hr_bpm'), 1)}"
                if lap.get("avg_hr_bpm") is not None or lap.get("max_hr_bpm") is not None
                else "—"
            )
            climb = (
                f"{_fmt_number(lap.get('elevation_gain_m'), 1)}/{_fmt_number(lap.get('elevation_loss_m'), 1)}"
                if lap.get("elevation_gain_m") is not None or lap.get("elevation_loss_m") is not None
                else "—"
            )
            lines.append(
                f"| {lap.get('index', '—')} | {_fmt_number(lap.get('distance_m'), 2)} | "
                f"{_fmt_duration(lap.get('timer_s'))} | {_fmt_duration(lap.get('elapsed_s'))} | "
                f"{_fmt_pace(lap.get('pace_s_per_km'))} | {hr} | "
                f"{_fmt_number(lap.get('avg_cadence'), 1)} | {_fmt_number(lap.get('avg_power_w'), 1)} | {climb} |"
            )
    else:
        lines.append("- 无圈段记录；原始 splits/FIT 仍完整保留。")
    lines.append("")
    lines.append("## 天气（接口附近气象站观测，非跑步现场实测）")
    lines.append("")
    if weather.get("available"):
        temp_f = weather.get("temp_f")
        temp_c = weather.get("temp_c")
        lines.append(
            f"- 观测时间（原始值）：{_md_text(weather.get('issue_date_raw'))}；"
            f"温度：{_fmt_number(temp_f, 1)}°F ≈ {_fmt_number(temp_c, 1)}°C"
            "（Garmin 接口温度值按华氏度换算摄氏，仅作附近站点背景）；"
            f"湿度：{_fmt_number(weather.get('humidity_pct'), 1)}%；"
            f"风：{_md_text(weather.get('wind_direction'))}，原始风速值 {_fmt_number(weather.get('wind_speed_raw'), 1)}；"
            f"站点：{_md_text(weather.get('station'))}；描述：{_md_text(weather.get('description'))}。"
        )
        lines.append("- 该天气是接口返回的附近气象站观测，不是跑步现场实测，也不证明实际路面/体感。")
    else:
        lines.append("- 无天气原始字段；保留缺项，不推定为无风、无雨或特定温度。")
    lines.append("")
    lines.append("## 核验与原始来源")
    lines.append("")
    archive = entry.get("archive") if isinstance(entry.get("archive"), dict) else {}
    fits = [
        member
        for member in (archive.get("members") or [])
        if isinstance(member, dict) and str(member.get("name", "")).lower().endswith(".fit")
    ]
    for index, member in enumerate(fits, 1):
        label = "原始 FIT" if len(fits) == 1 else f"原始 FIT 成员 {index}"
        lines.append(
            f"- {label}：{_md_link(member.get('name') or 'FIT', member.get('saved_path'), md_dir)}"
            f"（sha256 `{member.get('sha256')}`，CRC32 `{member.get('crc32')}`，SDK 完整性通过）。"
        )
    if archive.get("zip_path"):
        lines.append(
            f"- 原始 ZIP：{_md_link(Path(str(archive['zip_path'])).name, archive['zip_path'], md_dir)}"
            f"（sha256 `{archive.get('received_sha256')}`；ZIP CRC 与全部成员 SHA-256 已核验）。"
        )
    elif archive.get("retained_content"):
        lines.append(
            f"- 原始包省略重复 ZIP（`{_md_text(archive.get('zip_action'))}`）；"
            f"保留的等价原件：{_md_link(Path(str(archive['retained_content'])).name, archive['retained_content'], md_dir)}。"
        )
    lines.append(f"- 核验审计清单：{_md_link('audit JSON', archive.get('audit_path'), md_dir)}。")
    dataset_paths = entry.get("datasets", {})
    dataset_links: list[str] = []
    for name in DATASETS:
        record = dataset_paths.get(name)
        if isinstance(record, dict) and record.get("path"):
            dataset_links.append(
                f"{_md_link(name, record['path'], md_dir)}（sha256 `{record.get('sha256')}`）"
            )
    lines.append("- API 原始 JSON（9 类完整保存）：" + "、".join(dataset_links) + "。")
    lines.append(f"- 分析摘要 JSON：{_md_link('analysis JSON', analysis_path, md_dir)}。")
    lines.append(
        f"- 一致性核对：FIT 记录 {_fmt_number(checks.get('fit_record_count'), 0)} 条、"
        f"FIT 圈 {_fmt_number(checks.get('fit_lap_count'), 0)} 圈、"
        f"API 圈 {_fmt_number(checks.get('api_lap_count'), 0)} 圈；"
        f"FIT 圈距离差 {_fmt_number(checks.get('fit_lap_distance_delta_m'), 3)} m、"
        f"计时差 {_fmt_number(checks.get('fit_lap_timer_delta_s'), 3)} s；"
        f"API 圈距离差 {_fmt_number(checks.get('api_lap_distance_delta_m'), 3)} m、"
        f"计时差 {_fmt_number(checks.get('api_lap_timer_delta_s'), 3)} s。"
    )
    lines.append("")
    lines.append("## 趋势与标记（仅基于增量清单中已同步记录）")
    lines.append("")
    prev = trends.get("previous_activity")
    if prev:
        lines.append(
            f"- 对比上一已同步活动 `{prev.get('activity_id')}`（{_md_text(prev.get('start_time_local'))}）："
            f"计时均配变化 {_fmt_number(trends.get('previous_pace_delta_s_per_km'), 3)} s/km"
            f"（{_fmt_number(trends.get('previous_pace_change_pct'), 2)}%）；"
            f"平均心率变化 {_fmt_number(trends.get('previous_avg_hr_delta_bpm'), 2)} bpm；"
            f"距离变化 {_fmt_number(trends.get('previous_distance_delta_m'), 2)} m；"
            f"训练负荷变化 {_fmt_number(trends.get('previous_training_load_delta'), 2)}。"
        )
    else:
        lines.append("- 暂无上一已同步活动可对比（本活动是增量清单中最早的完成记录）。")
    lines.append(
        f"- 滚动 7 日（含本活动，已同步 {_fmt_number(trends.get('rolling_7d_activities'), 0)} 次）："
        f"距离 {_fmt_number(trends.get('rolling_7d_distance_m'), 1)} m；"
        f"此前 7 日 {_fmt_number(trends.get('prior_7d_distance_m'), 1)} m；"
        f"变化 {_fmt_number(trends.get('rolling_7d_distance_change_pct'), 2)}%；"
        f"训练负荷 {_fmt_number(trends.get('rolling_7d_training_load'), 2)} / 此前 "
        f"{_fmt_number(trends.get('prior_7d_training_load'), 2)}。"
    )
    lines.append(f"- 范围说明：{_md_text(trends.get('scope_note'))}")
    lines.append("")
    if flags:
        for flag in flags:
            lines.append(
                f"- `{flag['code']}`（{flag['severity']}）：{_md_text(flag.get('detail'))}"
            )
    else:
        lines.append("- 无规则标记。")
    lines.append("- 标记为透明规则的数据/背景提示，不是医学诊断，也不替代主模型结合症状、用药与训练背景判断。")
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _finalize_manifest(
    manifest: dict[str, Any], root: Path, now_iso: str
) -> dict[str, Any]:
    ordered = sorted(
        manifest["activities"].items(), key=lambda item: _entry_sort_key(item[0], item[1])
    )
    history: list[dict[str, Any]] = []
    finalized: dict[str, dict[str, Any]] = {}

    for aid, entry in ordered:
        if not isinstance(entry, dict):
            continue
        if entry.get("origin") == "existing_state":
            continue
        _normalize_pending(entry)
        pending = entry["pending"]
        if pending.get("archive") or pending.get("datasets"):
            continue
        if not isinstance(entry.get("archive"), dict) or any(
            not isinstance(entry.get("datasets", {}).get(name), dict) for name in DATASETS
        ):
            continue

        signature = _data_signature(entry)
        derived = entry.get("derived")
        if not isinstance(derived, dict) or derived.get("_signature") != signature:
            try:
                derived = _derive_base(entry, root)
                derived["_signature"] = signature
                entry["derived"] = derived
            except Exception as exc:
                info = _classify_error(exc)
                entry["status"] = "partial"
                entry["pending"]["analysis_markdown"] = True
                entry["last_errors"] = [
                    {"stage": "analysis", **info}
                ]
                continue

        try:
            shoes = _compute_shoes(aid, manifest, derived)
            trends = _compute_trends(derived["summary"], history)
            flags = _compute_flags(derived, shoes, derived["checks"], derived["summary"], trends)
            summary = derived["summary"]
            date_local = summary.get("date_local") or "unknown-date"
            analysis = {
                "schema_version": 1,
                "activity_id": aid,
                "date_local": date_local,
                "start_time_local": summary.get("start_time_local"),
                "summary": summary,
                "shoes": shoes,
                "fit": derived["fit"],
                "checks": derived["checks"],
                "weather": derived["weather"],
                "laps": derived["laps"],
                "laps_source": derived["laps_source"],
                "empty_datasets": derived["empty_datasets"],
                "trends": trends,
                "flags": flags,
                "sources": {
                    "archive_received_sha256": (entry.get("archive") or {}).get("received_sha256"),
                    "datasets": {
                        name: {
                            "path": entry["datasets"][name].get("path"),
                            "sha256": entry["datasets"][name].get("sha256"),
                            "bytes": entry["datasets"][name].get("bytes"),
                            "empty": entry["datasets"][name].get("empty"),
                        }
                        for name in DATASETS
                    },
                },
                "manual_files_untouched": True,
            }
            analysis_bytes = _output_json_bytes(analysis)
            analysis_base = (
                root / GENERATED_REL / "分析摘要" / f"{date_local}_{aid}.json"
            )
            analysis_saved, analysis_action = store(analysis_base, analysis_bytes, root)
            markdown_bytes = _render_markdown(
                aid, entry, analysis, str(analysis_saved), root
            )
            markdown_base = (
                root / GENERATED_REL / "训练明细" / f"{date_local}_{aid}.md"
            )
            markdown_saved, markdown_action = store(
                markdown_base, markdown_bytes, root
            )
            old_analysis = entry.get("analysis_path")
            old_markdown = entry.get("markdown_path")
            entry["analysis_path"] = str(analysis_saved)
            entry["markdown_path"] = str(markdown_saved)
            entry["status"] = "complete"
            entry["pending"] = {
                "archive": False,
                "datasets": [],
                "analysis_markdown": False,
            }
            entry["last_errors"] = []
            entry["flags"] = [flag["code"] for flag in flags]
            entry["shoes_status"] = shoes["status"]
            if not entry.get("completed_at_local"):
                entry["completed_at_local"] = now_iso
            entry["last_finalized_at_local"] = now_iso
            entry["last_output_actions"] = {
                "analysis": analysis_action,
                "markdown": markdown_action,
            }
            if old_markdown and old_markdown != str(markdown_saved):
                entry["history"].append(
                    {
                        "observed_at_local": now_iso,
                        "kind": "generated_markdown_updated",
                        "old_path": old_markdown,
                        "new_path": str(markdown_saved),
                    }
                )
            if old_analysis and old_analysis != str(analysis_saved):
                entry["history"].append(
                    {
                        "observed_at_local": now_iso,
                        "kind": "generated_analysis_updated",
                        "old_path": old_analysis,
                        "new_path": str(analysis_saved),
                    }
                )
            finalized[aid] = analysis
            history.append(
                {
                    "activity_id": aid,
                    "date_local": date_local,
                    "summary": summary,
                }
            )
        except Exception as exc:
            info = _classify_error(exc)
            entry["status"] = "partial"
            pending = entry.setdefault("pending", {})
            pending["analysis_markdown"] = True
            entry["last_errors"] = [{"stage": "analysis", **info}]
    return finalized


# ---------------------------------------------------------------------------
# Result reporting


def _compact_archive_result(entry: dict[str, Any]) -> dict[str, Any] | None:
    archive = entry.get("archive")
    if not isinstance(archive, dict):
        return None
    return {
        "status": archive.get("status"),
        "received_sha256": archive.get("received_sha256"),
        "received_bytes": archive.get("received_bytes"),
        "zip_action": archive.get("zip_action"),
        "zip_path": archive.get("zip_path"),
        "retained_content": archive.get("retained_content"),
        "zip_crc_passed": archive.get("zip_crc_passed"),
        "all_fit_integrity_passed": archive.get("all_fit_integrity_passed"),
        "members": [
            {
                "name": m.get("name"),
                "bytes": m.get("bytes"),
                "crc32": m.get("crc32"),
                "sha256": m.get("sha256"),
                "fit_integrity": m.get("fit_integrity"),
                "saved_path": m.get("saved_path"),
                "action": m.get("action"),
            }
            for m in (archive.get("members") or [])
            if isinstance(m, dict)
        ],
        "audit_path": archive.get("audit_path"),
    }


def _compact_datasets(entry: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in DATASETS:
        record = entry.get("datasets", {}).get(name)
        if isinstance(record, dict):
            result[name] = {
                "status": record.get("status"),
                "path": record.get("path"),
                "sha256": record.get("sha256"),
                "bytes": record.get("bytes"),
                "action": record.get("action"),
                "empty": record.get("empty"),
            }
    return result


def _load_generated_analysis(entry: dict[str, Any], root: Path) -> dict[str, Any] | None:
    path = entry.get("analysis_path")
    saved = _safe_existing_file(path, root)
    if saved is None:
        return None
    try:
        data = json.loads(saved.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _aggregate_manifest(manifest: dict[str, Any], root: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    complete_ids = [
        aid
        for aid, entry in manifest["activities"].items()
        if isinstance(entry, dict) and entry.get("status") == "complete"
    ]
    pending_ids = [
        aid
        for aid, entry in manifest["activities"].items()
        if isinstance(entry, dict) and entry.get("status") != "complete"
    ]
    total_distance = 0.0
    total_duration = 0.0
    by_type: dict[str, int] = {}
    confirmed: list[dict[str, Any]] = []
    unconfirmed: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    by_shoe_distance: dict[str, float] = {}
    complete_analyses: list[tuple[str, dict[str, Any]]] = []
    for aid, entry in sorted(
        manifest["activities"].items(), key=lambda item: _entry_sort_key(item[0], item[1])
    ):
        if not isinstance(entry, dict) or entry.get("status") != "complete":
            continue
        analysis = _load_generated_analysis(entry, root)
        if not analysis:
            continue
        complete_analyses.append((aid, analysis))
        summary = analysis.get("summary") or {}
        distance = _number(summary.get("distance_m"))
        duration = _number(summary.get("duration_s"))
        if distance is not None:
            total_distance += float(distance)
        if duration is not None:
            total_duration += float(duration)
        activity_type = summary.get("activity_type") or "unknown"
        by_type[activity_type] = by_type.get(activity_type, 0) + 1
        shoes = analysis.get("shoes") or {}
        row = {
            "activity_id": aid,
            "date_local": analysis.get("date_local"),
            "shoe": shoes.get("confirmed"),
            "associated_gear": shoes.get("associated_gear") or [],
            "distance_m": distance,
            "conflict": bool(shoes.get("conflict")),
        }
        if shoes.get("status") == "confirmed":
            confirmed.append(row)
            shoe = str(shoes.get("confirmed"))
            by_shoe_distance[shoe] = round(
                by_shoe_distance.get(shoe, 0.0) + float(distance or 0.0), 3
            )
            if shoes.get("conflict"):
                conflicts.append(row)
        else:
            unconfirmed.append(row)

    latest_trends = None
    latest_entry_info = None
    if complete_analyses:
        latest_aid, latest_analysis = complete_analyses[-1]
        latest_trends = {
            "activity_id": latest_aid,
            "date_local": latest_analysis.get("date_local"),
            **latest_analysis.get("trends", {}),
        }
        latest_entry_info = {
            "activity_id": latest_aid,
            "date_local": latest_analysis.get("date_local"),
            "avg_pace_s_per_km": (latest_analysis.get("summary") or {}).get("avg_pace_s_per_km"),
            "avg_hr_bpm": (latest_analysis.get("summary") or {}).get("avg_hr_bpm"),
            "distance_m": (latest_analysis.get("summary") or {}).get("distance_m"),
        }
    totals = {
        "completed_activities": len(complete_ids),
        "pending_activities": len(pending_ids),
        "total_distance_m": round(total_distance, 3),
        "total_duration_s": round(total_duration, 3),
        "counts_by_type": dict(sorted(by_type.items())),
        "confirmed_shoe_activities": len(confirmed),
        "unconfirmed_shoe_activities": len(unconfirmed),
        "shoe_conflicts": len(conflicts),
        "confirmed_distance_m_by_shoe": dict(sorted(by_shoe_distance.items())),
    }
    shoes_view = {
        "confirmed": confirmed,
        "unconfirmed": unconfirmed,
        "conflicts": conflicts,
        "confirmed_distance_m_by_shoe": dict(sorted(by_shoe_distance.items())),
        "note": "仅本人已确认活动计入 confirmed_distance_m_by_shoe；未确认关联装备不计入真实鞋累计。",
    }
    trends_view = {
        "scope": "仅基于新原子清单中已完成的活动，不含未同步/手工活动。",
        "activities_considered": len(complete_analyses),
        "latest": latest_entry_info,
        "latest_trends": latest_trends,
    }
    return totals, shoes_view, trends_view


def _build_result(
    *,
    status: str,
    dry_run: bool,
    manifest: dict[str, Any],
    manifest_before: dict[str, Any],
    recorded_ids: set[str],
    discovery: dict[str, Any],
    prior_candidates: list[str],
    new_ids: list[str],
    changed_ids: list[str],
    pending_before: set[str],
    root: Path,
    state_warning: str | None,
    stop_type: str | None,
    candidate_order: list[str],
    finalized: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    manifest_path = root / MANIFEST_REL
    generated_dir = root / GENERATED_REL
    scan = discovery["scan"]
    candidate_reasons = discovery["candidate_reasons"]
    pagination = {
        "pages_fetched": scan["pages_fetched"],
        "list_calls": scan["list_calls"],
        "page_size": scan["page_size"],
        "max_pages": scan["max_pages"],
        "scanned_ids": scan["scanned_ids"],
        "resume_used": scan["resume_used"],
        "truncated": scan["checkpoint"] is not None,
        "warnings": scan["warnings"],
    }
    warnings: list[str] = list(scan["warnings"])
    warnings.extend(discovery["warnings"])
    if state_warning:
        warnings.append(state_warning)

    gaps: list[dict[str, Any]] = []
    if scan["checkpoint"] is not None:
        gaps.append(
            {
                "stage": "pagination",
                "error_type": "bounded_scan_checkpoint_remaining",
                "detail": "已达本次翻页上限；下一次运行继续从清单检查点续扫。",
            }
        )

    if dry_run:
        planned: list[dict[str, Any]] = []
        for aid in candidate_order:
            entry = manifest["activities"].get(aid)
            if not isinstance(entry, dict):
                continue
            pending = entry.get("pending") or {}
            planned.append(
                {
                    "activity_id": aid,
                    "reasons": list(candidate_reasons.get(aid, [])),
                    "archive_download": bool(pending.get("archive")),
                    "datasets": list(pending.get("datasets") or []),
                    "analysis_markdown": bool(pending.get("analysis_markdown")),
                    "current_status": entry.get("status"),
                }
            )
        return {
            "status": "preview",
            "dry_run": True,
            "no_files_written": True,
            "scope": {
                "source_state": STATE_FILENAME,
                "manifest": str(manifest_path),
                "generated_dir": str(generated_dir),
                "recorded_ids_in_state": len(recorded_ids),
                "manifest_entries_before": len(manifest_before.get("activities", {})),
            },
            "pagination": pagination,
            "new_ids": list(new_ids),
            "changed_ids": list(changed_ids),
            "pending_gap_ids": sorted(
                aid for aid in pending_before if aid not in set(new_ids) | set(changed_ids)
            ),
            "planned_actions": planned,
            "counts": {
                "new": len(new_ids),
                "changed": len(changed_ids),
                "pending_gap": len(pending_before),
                "planned": len(planned),
            },
            "gaps": gaps,
            "warnings": warnings,
            "manifest_path": str(manifest_path),
            "generated_dir": str(generated_dir),
            "confirmed_shoes_preview": manifest.get("shoe_confirmations", {}),
            "note": "预览仅读取活动列表与本地清单，不下载 FIT/ZIP/API 数据，不写清单或生成文件。",
        }

    activities_result: dict[str, Any] = {}
    batch_flags: list[dict[str, Any]] = []
    completed_candidates: list[str] = []
    pending_candidates: list[str] = []
    for aid in candidate_order:
        entry = manifest["activities"].get(aid)
        if not isinstance(entry, dict):
            continue
        analysis = finalized.get(aid) if finalized else None
        if analysis is None:
            analysis = _load_generated_analysis(entry, root) if entry.get("status") == "complete" else None
        if entry.get("status") == "complete":
            completed_candidates.append(aid)
        else:
            pending_candidates.append(aid)
        for error in entry.get("last_errors", []):
            if isinstance(error, dict):
                gaps.append(
                    {
                        "activity_id": aid,
                        "stage": error.get("stage"),
                        "error_type": error.get("error_type"),
                    }
                )
        item: dict[str, Any] = {
            "status": entry.get("status"),
            "reasons": list(candidate_reasons.get(aid, [])),
            "archive": _compact_archive_result(entry),
            "datasets": _compact_datasets(entry),
            "pending": entry.get("pending"),
            "analysis_path": entry.get("analysis_path"),
            "markdown_path": entry.get("markdown_path"),
            "errors": entry.get("last_errors", []),
            "history_count": len(entry.get("history", [])),
        }
        if isinstance(analysis, dict):
            item["summary"] = analysis.get("summary")
            item["shoes"] = analysis.get("shoes")
            item["fit"] = analysis.get("fit")
            item["checks"] = analysis.get("checks")
            item["trends"] = analysis.get("trends")
            item["flags"] = analysis.get("flags")
            for flag in analysis.get("flags", []):
                batch_flags.append({"activity_id": aid, **flag})
        activities_result[aid] = item
        if entry.get("status") != "complete" and not entry.get("last_errors"):
            gaps.append(
                {
                    "activity_id": aid,
                    "stage": "activity",
                    "error_type": "not_attempted_after_stop" if stop_type else "pending",
                }
            )
    # Include unresolved manifest entries that were not candidates this run
    # (should not normally happen because pending entries are carried over).
    for aid, entry in manifest["activities"].items():
        if aid in activities_result or not isinstance(entry, dict):
            continue
        if entry.get("status") != "complete":
            gaps.append({"activity_id": aid, "stage": "activity", "error_type": "pending"})

    totals, shoes_view, trends_view = _aggregate_manifest(manifest, root)
    if stop_type:
        gaps.append(
            {
                "stage": "run",
                "error_type": stop_type,
                "detail": "遇到认证/限流/连接/凭据类错误后停止后续网络请求，保留待续状态。",
            }
        )
    final_status = "complete" if status == "complete" and not gaps else "partial"

    return {
        "status": final_status,
        "dry_run": False,
        "scope": {
            "source_state": STATE_FILENAME,
            "manifest": str(manifest_path),
            "generated_dir": str(generated_dir),
            "recorded_ids_in_state": len(recorded_ids),
            "manifest_entries_before": len(manifest_before.get("activities", {})),
            "manifest_entries_after": len(manifest.get("activities", {})),
        },
        "pagination": pagination,
        "new_ids": list(new_ids),
        "changed_ids": list(changed_ids),
        "pending_gap_ids": sorted(
            aid for aid in pending_before if aid not in set(new_ids) | set(changed_ids)
        ),
        "processed_ids": list(candidate_order),
        "completed_ids": completed_candidates,
        "pending_ids": [
            aid
            for aid, entry in manifest["activities"].items()
            if isinstance(entry, dict) and entry.get("status") != "complete"
        ],
        "activities": activities_result,
        "summary": {
            "batch": {
                "new": len(new_ids),
                "changed": len(changed_ids),
                "processed": len(candidate_order),
                "completed": len(completed_candidates),
                "pending": len(pending_candidates),
            },
            "manifest_totals": totals,
        },
        "trends": trends_view,
        "flags": batch_flags,
        "shoes": shoes_view,
        "gaps": gaps,
        "warnings": warnings,
        "stopped_early": bool(stop_type),
        "stopped_error_type": stop_type,
        "manifest_path": str(manifest_path),
        "manifest_written": True,
        "generated_dir": str(generated_dir),
        "automatic_schedule_created": False,
    }


# ---------------------------------------------------------------------------
# Main implementation


def _sync_transaction(
    garmin: Any,
    *,
    dry_run: bool,
    max_pages: int,
    page_size: int,
    refresh_ids: list[str],
    shoe_confirmations: dict[str, str],
    root_path: Path,
    now_iso: str,
) -> dict[str, Any]:
    recorded_ids, state_warning = _load_recorded_ids(root_path)
    manifest = _load_manifest(root_path)
    manifest_before = deepcopy(manifest)
    pending_before = {
        aid
        for aid, entry in manifest_before.get("activities", {}).items()
        if isinstance(entry, dict) and entry.get("status") != "complete"
    }

    discovery = _discover(
        garmin,
        manifest,
        recorded_ids,
        page_size=page_size,
        max_pages=max_pages,
        refresh_ids=refresh_ids,
        now_iso=now_iso,
    )
    _apply_confirmations(
        manifest,
        shoe_confirmations,
        discovery["candidate_reasons"],
        now_iso,
    )
    candidate_order = sorted(
        discovery["candidate_reasons"].keys(),
        key=lambda aid: _entry_sort_key(aid, manifest["activities"].get(aid, {})),
    )
    new_ids = discovery["scan"]["new_ids"]
    changed_ids = discovery["scan"]["changed_ids"]

    if dry_run:
        return _build_result(
            status="preview",
            dry_run=True,
            manifest=manifest,
            manifest_before=manifest_before,
            recorded_ids=recorded_ids,
            discovery=discovery,
            prior_candidates=candidate_order,
            new_ids=new_ids,
            changed_ids=changed_ids,
            pending_before=pending_before,
            root=root_path,
            state_warning=state_warning,
            stop_type=None,
            candidate_order=candidate_order,
        )

    manifest["updated_at_local"] = now_iso
    _atomic_write_json(root_path / MANIFEST_REL, manifest, root_path)

    stop_type: str | None = None
    for aid in candidate_order:
        if stop_type:
            break
        try:
            stop, error_type = _process_activity(
                garmin, manifest, aid, root_path, now_iso
            )
            if stop and error_type:
                stop_type = error_type
        except Exception as exc:
            info = _classify_error(exc)
            entry = manifest["activities"].get(aid)
            if isinstance(entry, dict):
                entry.setdefault("last_errors", []).append(
                    {"stage": "activity", **info}
                )
                entry["status"] = "partial"
            if info["error_type"] in STOP_ERROR_TYPES:
                stop_type = info["error_type"]
        manifest["updated_at_local"] = now_iso
        _atomic_write_json(root_path / MANIFEST_REL, manifest, root_path)

    finalized = _finalize_manifest(manifest, root_path, now_iso)
    manifest["updated_at_local"] = now_iso
    manifest["last_run"] = {
        "finished_at_local": now_iso,
        "dry_run": False,
        "new_ids": list(new_ids),
        "changed_ids": list(changed_ids),
        "processed_ids": list(candidate_order),
        "stopped_error_type": stop_type,
        "status": "partial" if stop_type else "ok",
    }
    _atomic_write_json(root_path / MANIFEST_REL, manifest, root_path)

    # Decide status after finalization from actual manifest state and gaps.
    unresolved = any(
        isinstance(entry, dict) and entry.get("status") != "complete"
        for entry in manifest["activities"].values()
    )
    has_checkpoint = manifest.get("scan", {}).get("checkpoint") is not None
    status = "partial" if (unresolved or has_checkpoint or stop_type) else "complete"
    return _build_result(
        status=status,
        dry_run=False,
        manifest=manifest,
        manifest_before=manifest_before,
        recorded_ids=recorded_ids,
        discovery=discovery,
        prior_candidates=candidate_order,
        new_ids=new_ids,
        changed_ids=changed_ids,
        pending_before=pending_before,
        root=root_path,
        state_warning=state_warning,
        stop_type=stop_type,
        candidate_order=candidate_order,
        finalized=finalized,
    )


def sync_incremental(
    garmin: Any,
    *,
    dry_run: bool = True,
    max_pages: int = 3,
    page_size: int = 20,
    refresh_ids: list[str] | None = None,
    shoe_confirmations: dict[str, str] | None = None,
    root: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one preview or real incremental sync.

    Dry-run preview never creates or locks the lock file.  A real sync holds
    the private non-blocking interprocess lock from before reading legacy
    state/manifest until after the final atomic manifest write (and result
    build), so concurrent real writers cannot lose each other's updates.
    """
    dry_run, max_pages, page_size, refresh_ids, shoe_confirmations = _validate_arguments(
        dry_run, max_pages, page_size, refresh_ids, shoe_confirmations
    )
    root_path = (Path(root) if root is not None else GARMIN_ROOT).resolve()
    now_iso = _now_iso(now)
    if dry_run:
        return _sync_transaction(
            garmin,
            dry_run=True,
            max_pages=max_pages,
            page_size=page_size,
            refresh_ids=refresh_ids,
            shoe_confirmations=shoe_confirmations,
            root_path=root_path,
            now_iso=now_iso,
        )
    with _hold_sync_lock(root_path):
        return _sync_transaction(
            garmin,
            dry_run=False,
            max_pages=max_pages,
            page_size=page_size,
            refresh_ids=refresh_ids,
            shoe_confirmations=shoe_confirmations,
            root_path=root_path,
            now_iso=now_iso,
        )


# ---------------------------------------------------------------------------
# Raw FastMCP registration


def register(app: Any, client: Callable[[], Any]) -> Any:
    """Register the one-click tool on a raw FastMCP-compatible app.

    ``client`` is a zero-argument callable returning a ``Garmin`` client.  It is
    invoked lazily only when the tool is actually called.
    """

    @app.tool(structured_output=False)
    def sync_garmin_incremental(
        dry_run: bool = True,
        max_pages: int = 3,
        page_size: int = 20,
        refresh_ids: list[str] | None = None,
        shoe_confirmations: dict[str, str] | None = None,
    ) -> str:
        """Preview or run bounded incremental Garmin China activity sync.

        Defaults to dry_run=true (preview, no files written).  Set
        dry_run=false to download/verify original ZIP/FIT members and all nine
        raw API datasets, then generate dated training markdown and analysis
        JSON without modifying manual logs/state or creating a schedule.
        """
        try:
            dry_run, max_pages, page_size, refresh_ids, shoe_confirmations = _validate_arguments(
                dry_run, max_pages, page_size, refresh_ids, shoe_confirmations
            )
            garmin = client()
            if garmin is None:
                raise SyncError("client_unavailable", "client 工厂未返回 Garmin 客户端")
            result = sync_incremental(
                garmin,
                dry_run=dry_run,
                max_pages=max_pages,
                page_size=page_size,
                refresh_ids=refresh_ids,
                shoe_confirmations=shoe_confirmations,
            )
            return json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            info = _classify_error(exc)
            return json.dumps(
                {
                    "status": "error",
                    "dry_run": bool(dry_run),
                    **info,
                },
                ensure_ascii=False,
                allow_nan=False,
            )

    return app

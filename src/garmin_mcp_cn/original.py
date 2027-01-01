"""Lossless, collision-safe Garmin ORIGINAL package storage."""
from __future__ import annotations
import hashlib, io, json, os, re, stat, sys, zipfile
from pathlib import Path, PurePosixPath

from .paths import account_root
GARMIN_ROOT = account_root() / 'garmin connect'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_dir(path: Path, root: Path) -> None:
    root = root.resolve()
    if not path.resolve().is_relative_to(root):
        raise ValueError('directory escapes Garmin project root')
    path.mkdir(parents=True, exist_ok=True)
    if not path.resolve().is_relative_to(root):
        raise ValueError('directory escapes Garmin project root')


def store(path: Path, content: bytes, root: Path) -> tuple[Path, str]:
    safe_dir(path.parent, root)
    digest = sha(content)
    candidates = (path, path.with_name(f'{path.stem}-{digest}{path.suffix}'))
    for candidate in candidates:
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        except FileExistsError:
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError('existing path is not a regular file')
            if candidate.read_bytes() == content:
                return candidate, 'reused'
            continue
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        return candidate, 'created'
    raise FileExistsError('content-addressed filename collision')


def valid_member(info: zipfile.ZipInfo) -> bool:
    name = info.filename
    p = PurePosixPath(name)
    return bool(name and not p.is_absolute() and not re.match(r'^[A-Za-z]:', name)
                and '\\' not in name and all(part not in ('.', '..') for part in p.parts)
                and not stat.S_ISLNK(info.external_attr >> 16))


def archive_original(activity_id: int, payload: bytes, root: Path = GARMIN_ROOT) -> dict:
    from garmin_fit_sdk import Decoder, Stream
    aid = int(activity_id)
    if aid <= 0: raise ValueError('activity id must be positive')
    root = root.resolve()
    target = root / 'MCP原始数据' / str(aid)
    safe_dir(target, root)
    digest = sha(payload)
    report = {'activity_id': aid, 'received_sha256': digest, 'received_bytes': len(payload), 'members': []}
    try:
        if not zipfile.is_zipfile(io.BytesIO(payload)):
            raise ValueError('response is not a ZIP archive')
        with zipfile.ZipFile(io.BytesIO(payload)) as z:
            infos = z.infolist()
            has_metadata = bool(z.comment or any(i.comment or i.extra for i in infos))
            if len(infos) > 256 or sum(i.file_size for i in infos) > 256 * 1024 * 1024:
                raise ValueError('ZIP exceeds member or expanded-size limits')
            if any(not valid_member(i) for i in infos): raise ValueError('unsafe ZIP member path or symlink')
            if len({i.filename for i in infos}) != len(infos): raise ValueError('duplicate ZIP member names')
            bad = z.testzip()
            if bad: raise ValueError('ZIP member CRC failed')
            files = [(i, z.read(i)) for i in infos if not i.is_dir()]
            if not files: raise ValueError('ZIP contains no files')
            fits = []
            for info, data in files:
                entry = {'name': info.filename, 'bytes':len(data), 'crc32':f'{info.CRC:08x}', 'sha256':sha(data)}
                if info.filename.lower().endswith('.fit'):
                    valid=bool(Decoder(Stream.from_byte_array(bytearray(data))).check_integrity())
                    entry['fit_integrity']=valid
                    if not valid: raise ValueError('FIT integrity check failed')
                    fits.append((info,data,entry))
                report['members'].append(entry)
            if not fits: raise ValueError('ZIP contains no FIT')
        single = len(infos)==1 and len(fits)==1
        canonical = root / f'{aid}_ACTIVITY.fit'
        canonical_equal = single and canonical.is_file() and not canonical.is_symlink() and canonical.read_bytes() == fits[0][1]
        existed_equal = canonical_equal and not has_metadata
        report['zip_has_comments_or_extra_metadata'] = has_metadata
        report['canonical_content_conflict'] = bool(single and canonical.exists() and not canonical_equal)
        for info,data,entry in fits:
            requested = canonical if single else target / f'{aid}-{sha(data)}.fit'
            saved,action=store(requested,data,root)
            entry.update({'saved_path':str(saved), 'action':action})
        if existed_equal:
            report['zip_action']='omitted_verified_duplicate_single_fit'
            report['retained_content']=str(canonical)
        else:
            zip_path, action=store(target / f'{aid}-{digest}.zip',payload,root)
            report.update(zip_action=action,zip_path=str(zip_path))
        report.update(status='ok',zip_crc_passed=True,all_fit_integrity_passed=True)
    except Exception as e:
        quarantine,action=store(target / f'quarantine-{digest}.bin',payload,root)
        report.update(status='rejected',error_type=type(e).__name__,reason=str(e),quarantine_path=str(quarantine),quarantine_action=action)
    audit_bytes=json.dumps(report,ensure_ascii=False,indent=2,sort_keys=True).encode()
    audit,_=store(target / f'audit-{digest}.json',audit_bytes,root)
    report['audit_path']=str(audit)
    return report

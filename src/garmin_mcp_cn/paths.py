import json
import os
import re
import tempfile
import time
import errno
from contextlib import contextmanager
from pathlib import Path

from . import locks

_root = None


def private(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("Unsafe directory")
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        path.chmod(0o700)
    return path


def validate(name):
    if not re.fullmatch("[a-z][a-z0-9_-]{0,30}", name):
        raise ValueError("Invalid profile")


def profile_dir(name):
    validate(name)
    return private(private(Path.home() / ".garmin-mcp-cn") / ("profile-" + name))


def bind(root):
    # Extension modules resolve their stores on import. Never switch in-process.
    global _root
    if _root is not None and root != _root:
        raise RuntimeError("Restart to switch accounts")
    _root = root


def account_root():
    if _root is None:
        raise RuntimeError("Profile not authenticated")
    return _root


@contextmanager
def exclusive(root, wait=0):
    with (root / "session.lock").open("a+b") as f:
        deadline = time.monotonic() + wait
        while True:
            try:
                locks.flock(f, locks.LOCK_EX | locks.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    raise BlockingIOError("profile busy") from exc
                time.sleep(0.15)
        yield


def save(path, obj):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("Unsafe file")
    return json.loads(path.read_text(encoding="utf-8"))

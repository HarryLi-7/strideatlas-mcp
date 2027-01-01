"""Advisory exclusive locks for the local single-user store."""
import os

if os.name != "nt":
    from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
else:
    import msvcrt

    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def flock(file, flags):
        fd = file if isinstance(file, int) else file.fileno()
        mode = msvcrt.LK_UNLCK if flags == LOCK_UN else (
            msvcrt.LK_NBLCK if flags & LOCK_NB else msvcrt.LK_LOCK
        )
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, mode, 1)

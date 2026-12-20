"""Windows/Linux에서 프로세스 단위 파일 잠금을 획득하고 자동 해제한다."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path


def reconciliation_lock_path(database_path):
    """같은 DB의 일일 점검과 수동 잔고 해결 작업을 직렬화한다."""
    path = Path(database_path).resolve()
    return path.with_suffix(path.suffix + ".reconciliation.lock")


@contextmanager
def execution_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            lock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(handle, fcntl.LOCK_UN)
        try:
            lock()
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            unlock()

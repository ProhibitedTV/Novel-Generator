"""Process-held ownership for an explicitly exclusive local SQLite worker."""
from contextlib import contextmanager
import errno
from pathlib import Path
import os

from sqlalchemy.engine import make_url


_LOCK_CONTENTION = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}


@contextmanager
def exclusive_worker_lease(settings):
    if not settings.worker_exclusive:
        yield False
        return
    url = make_url(settings.database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:" or url.database.startswith("file:"):
        raise RuntimeError("Exclusive worker ownership requires a local SQLite database file.")
    database = Path(url.database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    # Never unlink a lock file: replacing its inode can let two workers own it.
    with database.with_name(database.name + ".worker.lock").open("a+b") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _LOCK_CONTENTION:
                raise RuntimeError("Another exclusive worker owns this database; refusing to recover its runs.") from exc
            raise RuntimeError(
                "Could not acquire the exclusive worker lock for this SQLite database; refusing to recover its runs."
            ) from exc
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

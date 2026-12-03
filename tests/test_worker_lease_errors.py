import errno
import os

import pytest

from novel_generator import worker
from novel_generator.services.worker_lease import exclusive_worker_lease
from novel_generator.settings import Settings


@pytest.mark.parametrize(("error_number", "message"), [
    (errno.EAGAIN, "Another exclusive worker"),
    (errno.EIO, "Could not acquire the exclusive worker lock"),
])
def test_worker_does_not_migrate_or_recover_when_lock_fails(tmp_path, monkeypatch, error_number, message):
    fcntl = pytest.importorskip("fcntl")
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'book.db').as_posix()}", worker_exclusive=True)
    fd = None

    def reject(file_descriptor, operation):
        nonlocal fd
        fd = file_descriptor
        raise OSError(error_number, "synthetic lock failure")

    monkeypatch.setattr(fcntl, "flock", reject)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "configure_logging", lambda _: None)
    monkeypatch.setattr(worker, "run_migrations", lambda: pytest.fail("migrated without ownership"))
    monkeypatch.setattr(worker, "recover_incomplete_runs", lambda *a, **kw: pytest.fail("recovered without ownership"))
    with pytest.raises(RuntimeError, match=message) as error:
        worker.run()
    assert error.value.__cause__.errno == error_number
    assert fd is not None
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF


def test_lock_handle_closes_even_when_unlock_fails(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'book.db').as_posix()}", worker_exclusive=True)
    original_flock = fcntl.flock
    fd = None

    def reject_unlock(file_descriptor, operation):
        nonlocal fd
        fd = file_descriptor
        if operation == fcntl.LOCK_UN:
            raise OSError(errno.EIO, "synthetic unlock failure")
        return original_flock(file_descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", reject_unlock)
    with pytest.raises(OSError, match="synthetic unlock failure"):
        with exclusive_worker_lease(settings) as owner:
            assert owner
    assert fd is not None
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF
    monkeypatch.setattr(fcntl, "flock", original_flock)
    with exclusive_worker_lease(settings) as owner:
        assert owner

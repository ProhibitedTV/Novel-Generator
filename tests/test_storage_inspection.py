import hashlib
from pathlib import Path
import sqlite3

from novel_generator.services.storage_inspection import inspect_store, inspect_stores


def make_store(path: Path, *, runs: int):
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE projects (id INTEGER PRIMARY KEY, title TEXT)')
        connection.execute('CREATE TABLE generation_runs (id INTEGER PRIMARY KEY, manuscript TEXT)')
        connection.execute("INSERT INTO projects VALUES (1, 'Private book title')")
        connection.executemany('INSERT INTO generation_runs VALUES (?, ?)',
                               [(number, 'Unpublished manuscript') for number in range(runs)])


def test_missing_and_wrong_database_are_not_created_or_migrated(tmp_path):
    missing = tmp_path / 'missing' / 'book.db'
    assert inspect_store(missing)['error'] == 'database_missing'
    assert not missing.parent.exists()
    other = tmp_path / 'unrelated.db'
    with sqlite3.connect(other) as connection:
        connection.execute('CREATE TABLE private_notes (text TEXT)')
    before = other.read_bytes()
    assert inspect_store(other)['error'] == 'not_application_database'
    assert other.read_bytes() == before


def test_empty_active_store_with_saved_alternative_blocks_preflight_without_writes(tmp_path):
    active, saved = tmp_path / 'active.db', tmp_path / 'saved #1.db'
    make_store(active, runs=0)
    make_store(saved, runs=3)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    report, code = inspect_stores([active, saved])
    assert code == 2 and report['warnings']
    assert [s['counts']['generation_runs'] for s in report['stores']] == [0, 3]
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == before
    assert 'Private book title' not in str(report)
    assert 'Unpublished manuscript' not in str(report)


def test_expect_runs_distinguishes_empty_from_populated_store(tmp_path):
    database = tmp_path / 'book.db'
    make_store(database, runs=0)
    assert inspect_stores([database])[1] == 0
    assert inspect_stores([database], expect_runs=True)[1] == 2
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO generation_runs VALUES (1, 'private')")
    report, code = inspect_stores([database], expect_runs=True)
    assert code == 0 and not report['warnings']
    assert report['stores'][0]['counts']['generation_runs'] == 1


def test_corrupt_database_is_reported_without_repair(tmp_path):
    database = tmp_path / 'broken.db'
    database.write_bytes(b'not SQLite')
    report, code = inspect_stores([database], expect_runs=True)
    assert code == 1
    assert report['stores'][0]['error'] == 'DatabaseError'
    assert database.read_bytes() == b'not SQLite'

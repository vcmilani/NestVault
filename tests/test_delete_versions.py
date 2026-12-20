"""Exclusão de versões: uma transação por versão (nightly_cleanup._delete_versions)."""

import logging

import pytest
from sqlalchemy import event

import main as m
import nightly_cleanup as nc
from database import BackupID, BackupVersion, VersionFile

from conftest import make_backup, make_version, upload_file


def _seed(client, label="lbl", n=3):
    make_backup(client, label)
    for i in range(n):
        make_version(client, label, f"v{i}")
        for f in range(2):
            upload_file(client, label, f"v{i}", f"/{f}.txt", f"{label}-{i}-{f}".encode())
    db = m.SessionLocal()
    try:
        return [r.id for r in db.query(BackupVersion.id)
                .filter(BackupVersion.backup_label == label).order_by(BackupVersion.id)]
    finally:
        db.close()


def _files_per_version(label="lbl"):
    db = m.SessionLocal()
    try:
        return {v.version_key: db.query(VersionFile).filter(VersionFile.version_id == v.id).count()
                for v in db.query(BackupVersion).filter(BackupVersion.backup_label == label)}
    finally:
        db.close()


def _fail_on_nth_version_delete(monkeypatch, n):
    """Falha depois de apagar os VersionFile da n-ésima versão, antes do commit."""
    engine = m.SessionLocal.kw["bind"]
    seen = {"n": 0}

    def boom(conn, cursor, statement, params, context, executemany):
        if statement.startswith("DELETE FROM backup_versions"):
            seen["n"] += 1
            if seen["n"] == n:
                raise RuntimeError("queda no meio")
    event.listen(engine, "before_cursor_execute", boom)
    return lambda: event.remove(engine, "before_cursor_execute", boom)


def test_one_commit_per_version_with_pause_between(client, monkeypatch):
    ids = _seed(client)
    pauses = []
    monkeypatch.setattr(nc.time, "sleep", pauses.append)
    db = m.SessionLocal()
    commits = []
    event.listen(db, "after_commit", lambda s: commits.append(1))
    try:
        assert nc._delete_versions(db, ids) == 6
    finally:
        db.close()
    assert len(commits) == 3
    assert pauses == [nc._WRITE_PAUSE_SECONDS] * 2
    assert _files_per_version() == {}


def test_interrupted_delete_never_leaves_partial_version(client, monkeypatch):
    ids = _seed(client)
    undo = _fail_on_nth_version_delete(monkeypatch, 2)
    db = m.SessionLocal()
    try:
        with pytest.raises(RuntimeError):
            nc._delete_versions(db, ids)
        db.rollback()
    finally:
        undo()
        db.close()
    assert _files_per_version() == {"v1": 2, "v2": 2}


def test_interrupted_backup_delete_can_be_retried(client, monkeypatch):
    _seed(client)
    undo = _fail_on_nth_version_delete(monkeypatch, 2)
    try:
        with pytest.raises(RuntimeError):
            client.delete("/backups/lbl")
    finally:
        undo()
    assert _files_per_version() == {"v1": 2, "v2": 2}  # sai a mais antiga primeiro

    assert client.delete("/backups/lbl").status_code == 200
    db = m.SessionLocal()
    try:
        assert db.query(BackupID).filter(BackupID.label == "lbl").count() == 0
        assert db.query(VersionFile).count() == 0
    finally:
        db.close()


def test_backup_delete_takes_version_created_meanwhile(client, monkeypatch):
    _seed(client)
    real = nc._delete_versions

    def with_late_version(db, ids):
        n = real(db, ids)
        make_version(client, "lbl", "tardia")
        upload_file(client, "lbl", "tardia", "/t.txt", b"tardia")
        return n
    monkeypatch.setattr(m, "_delete_versions", with_late_version)
    assert client.delete("/backups/lbl").status_code == 200
    assert _files_per_version() == {}


def test_slow_transaction_is_logged(client, monkeypatch, caplog):
    ids = _seed(client, n=1)
    monkeypatch.setattr(nc, "_SLOW_DELETE_SECONDS", 0.0)
    db = m.SessionLocal()
    try:
        with caplog.at_level(logging.WARNING, logger="backup-server"):
            nc._delete_versions(db, ids)
    finally:
        db.close()
    assert f"versão id={ids[0]} (2 arquivo(s)) segurou o banco" in caplog.text

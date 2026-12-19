"""Backup do banco SQLite para os volumes (v10.6.1).

Um snapshot por execução, validado com PRAGMA quick_check, comprimido para cada
volume em .db.gz com escrita atômica (.tmp oculto + os.replace).
"""
import gzip
import os
import sqlite3
import threading
import time
from collections import namedtuple

import pytest
from sqlalchemy.orm import sessionmaker

import database as db_mod
import db_backup
from database import MaintenanceJob

from conftest import _make_engine

_DU = namedtuple("DU", ["total", "used", "free"])


@pytest.fixture
def env(tmp_path, monkeypatch):
    # Banco "de produção" a ser copiado: um SQLite comum com algumas linhas.
    src = tmp_path / "live.db"
    conn = sqlite3.connect(src)
    conn.execute("PRAGMA journal_mode=WAL")  # como o engine do servidor
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"linha {i}" * 20,) for i in range(500)])
    conn.commit()
    conn.close()

    # Banco do MaintenanceJob (separado do copiado, para o teste ler o status).
    engine = _make_engine(tmp_path / "jobs.db")
    db_mod.Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    vols = [tmp_path / "hdd1", tmp_path / "hdd2"]
    for v in vols:
        v.mkdir()

    # Disco do sistema (staging): fora do diretório do banco e dos HDDs.
    monkeypatch.setattr(db_backup, "SYSTEM_BACKUP_DIR", tmp_path / "system" / "_db_backups")
    (tmp_path / "system").mkdir()
    monkeypatch.setattr(db_backup, "DATABASE_URL", "")
    monkeypatch.setattr(db_backup, "DB_PATH", src)
    monkeypatch.setattr(db_backup, "SessionLocal", Session)
    monkeypatch.setattr(db_backup, "healthy_volumes", lambda: list(vols))
    monkeypatch.setattr(db_backup, "DB_BACKUP_RETENTION", 7)
    monkeypatch.setattr(db_backup.shutil, "disk_usage",
                        lambda p: _DU(10 ** 12, 0, 10 ** 12))
    return src, vols, Session


def _job(Session):
    db = Session()
    try:
        return db.query(MaintenanceJob).filter(MaintenanceJob.job_type == "db-backup").one()
    finally:
        db.close()


def _listing(vol):
    d = vol / "_db_backups"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_gz_em_cada_volume_restaura_o_banco(env, tmp_path):
    src, vols, Session = env
    res = db_backup.run_db_backup()

    assert res["db_type"] == "sqlite"
    assert len(res["files"]) == 2
    for vol in vols:
        names = _listing(vol)
        # Nenhum snapshot ou .tmp sobra: só o .db.gz final.
        assert len(names) == 1 and names[0].startswith("nestvault_db_") and names[0].endswith(".db.gz")
        restored = tmp_path / f"restored_{vol.name}.db"
        with gzip.open(vol / "_db_backups" / names[0], "rb") as f:
            restored.write_bytes(f.read())
        conn = sqlite3.connect(restored)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 500
        finally:
            conn.close()

    job = _job(Session)
    assert job.status == "done"
    assert "(gz)" in job.summary


def test_snapshot_gerado_uma_vez(env, monkeypatch):
    calls = []
    orig = db_backup._backup_sqlite
    monkeypatch.setattr(db_backup, "_backup_sqlite", lambda d: (calls.append(d), orig(d)))
    db_backup.run_db_backup()
    assert len(calls) == 1
    assert calls[0].name.startswith(".snapshot_")
    assert not calls[0].exists()


def test_rotacao_convive_com_db_antigos(env, monkeypatch):
    _, vols, _ = env
    monkeypatch.setattr(db_backup, "DB_BACKUP_RETENTION", 2)
    d = vols[0] / "_db_backups"
    d.mkdir()
    (d / "nestvault_db_20250101_010000.db").write_bytes(b"x")
    (d / "nestvault_db_20250102_010000.db").write_bytes(b"x")
    (d / "nestvault_db_20250103_010000.db.gz").write_bytes(b"x")

    res = db_backup.run_db_backup()

    names = _listing(vols[0])
    assert len(names) == 2
    assert names[0] == "nestvault_db_20250103_010000.db.gz"
    assert names[1].endswith(".db.gz") and names[1] != names[0]
    assert res["removed"] == 2


def test_quick_check_falho_nao_grava_nada(env, monkeypatch):
    _, vols, Session = env

    def boom(path):
        raise RuntimeError("snapshot do SQLite falhou no quick_check: page 3 corrupt")

    monkeypatch.setattr(db_backup, "_quick_check", boom)
    res = db_backup.run_db_backup()

    assert res["files"] == []
    assert "quick_check" in res["error"]
    for vol in vols:
        assert _listing(vol) == []
    job = _job(Session)
    assert job.status == "error"
    assert "quick_check" in job.summary


def test_volume_sem_espaco_e_pulado(env, monkeypatch):
    _, vols, Session = env
    full = vols[0]
    monkeypatch.setattr(
        db_backup.shutil, "disk_usage",
        lambda p: _DU(10 ** 12, 10 ** 12, 0) if str(p).startswith(str(full)) else _DU(10 ** 12, 0, 10 ** 12),
    )
    res = db_backup.run_db_backup()

    assert len(res["files"]) == 1 and str(vols[1]) in res["files"][0]
    assert _listing(full) == []
    job = _job(Session)
    assert job.status == "done"
    assert "espaço insuficiente em hdd1" in job.summary


def test_falha_na_compressao_nao_deixa_tmp(env, monkeypatch):
    _, vols, Session = env
    orig_replace = os.replace
    target = vols[0]

    def flaky_replace(a, b):
        if str(b).startswith(str(target)):
            raise OSError("I/O error")
        return orig_replace(a, b)

    monkeypatch.setattr(db_backup.os, "replace", flaky_replace)
    res = db_backup.run_db_backup()

    assert len(res["files"]) == 1
    assert _listing(target) == []  # nem .tmp, nem snapshot
    assert len(_listing(vols[1])) == 1


def test_restos_antigos_sao_limpos(env):
    _, vols, _ = env
    d = vols[0] / "_db_backups"
    d.mkdir()
    old = time.time() - 2 * 3600
    stale = [d / ".snapshot_20250101_010000.db", d / ".nestvault_db_20250101_010000.db.gz.tmp"]
    fresh = d / ".snapshot_99999999_999999.db"
    for f in stale + [fresh]:
        f.write_bytes(b"x")
    for f in stale:
        os.utime(f, (old, old))

    db_backup.run_db_backup()

    for f in stale:
        assert not f.exists()
    assert fresh.exists()  # recente: pode ser de uma execução em andamento


# ── Concorrência ────────────────────────────────────────────────────────────

def _jobs(Session):
    db = Session()
    try:
        return db.query(MaintenanceJob).filter(MaintenanceJob.job_type == "db-backup").all()
    finally:
        db.close()


def test_disparo_duplicado_e_ignorado(env):
    _, vols, Session = env
    assert db_backup._run_lock.acquire(blocking=False)
    try:
        res = db_backup.run_db_backup()
    finally:
        db_backup._run_lock.release()

    assert res["skipped"] is True and res["files"] == []
    assert _jobs(Session) == []
    for vol in vols:
        assert _listing(vol) == []


def test_espera_o_vacuum_terminar(env):
    _, vols, Session = env
    lock = db_mod.SQLITE_MAINTENANCE_LOCK
    assert lock.acquire(blocking=False)
    result = {}
    t = threading.Thread(target=lambda: result.update(db_backup.run_db_backup()))
    try:
        t.start()
        time.sleep(0.3)
        # Bloqueado antes de gravar qualquer coisa, inclusive o MaintenanceJob.
        assert t.is_alive()
        assert _jobs(Session) == []
        for vol in vols:
            assert _listing(vol) == []
    finally:
        lock.release()
    t.join(timeout=10)

    assert not t.is_alive()
    assert len(result["files"]) == 2
    assert not lock.locked()  # devolvido ao fim do backup


def test_vacuum_espera_o_backup(env, monkeypatch):
    """Lado inverso: o lock fica com o backup durante a cópia."""
    seen = []
    orig = db_backup._backup_sqlite

    def spy(dest):
        seen.append(db_mod.SQLITE_MAINTENANCE_LOCK.locked())
        orig(dest)

    monkeypatch.setattr(db_backup, "_backup_sqlite", spy)
    db_backup.run_db_backup()
    assert seen == [True]


def test_escrita_concorrente_durante_o_backup(env, monkeypatch, tmp_path):
    """WAL: o app continua gravando durante a cópia, e o snapshot sai consistente."""
    src, vols, _ = env
    orig = db_backup._backup_sqlite
    writer_done = threading.Event()

    def backup_with_writer(dest):
        # A escrita roda em outra thread com o backup já em curso no meio do
        # caminho: com WAL ela não pode ficar presa esperando o leitor.
        def write():
            c = sqlite3.connect(src, timeout=5)
            c.executemany("INSERT INTO t (v) VALUES (?)", [("nova",)] * 100)
            c.commit()
            c.close()
            writer_done.set()

        w = threading.Thread(target=write)
        w.start()
        orig(dest)
        w.join(timeout=10)

    monkeypatch.setattr(db_backup, "_backup_sqlite", backup_with_writer)
    res = db_backup.run_db_backup()
    assert writer_done.is_set()
    assert len(res["files"]) == 2

    restored = tmp_path / "restored.db"
    with gzip.open(res["files"][0], "rb") as f:
        restored.write_bytes(f.read())
    conn = sqlite3.connect(restored)
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] in (500, 600)
    finally:
        conn.close()


def test_caminho_com_caracteres_especiais(env, tmp_path, monkeypatch):
    """O snapshot (e o quick_check, que abre por URI) fica no disco do sistema."""
    system = tmp_path / "ssd #1?%"
    system.mkdir()
    monkeypatch.setattr(db_backup, "SYSTEM_BACKUP_DIR", system / "_db_backups")
    weird = tmp_path / "hdd #1?%"
    weird.mkdir()
    monkeypatch.setattr(db_backup, "healthy_volumes", lambda: [weird])
    res = db_backup.run_db_backup()
    assert len(res["files"]) == 1
    assert _listing(weird)[0].endswith(".db.gz")


# ── Gerado no disco do sistema, copiado para os HDDs ─────────────────────────

def test_gerado_uma_vez_no_disco_principal_e_movido(env, tmp_path, monkeypatch):
    src, vols, _ = env
    gz_calls, copy_calls, snaps = [], [], []
    orig_gz, orig_copy, orig_bk = db_backup._write_gz_atomic, db_backup._copy_atomic, db_backup._backup_sqlite
    monkeypatch.setattr(db_backup, "_write_gz_atomic", lambda a, b: (gz_calls.append(b), orig_gz(a, b))[1])
    monkeypatch.setattr(db_backup, "_copy_atomic", lambda a, b: (copy_calls.append(b), orig_copy(a, b))[1])
    monkeypatch.setattr(db_backup, "_backup_sqlite", lambda d: (snaps.append(d), orig_bk(d))[1])

    res = db_backup.run_db_backup()

    local = db_backup.SYSTEM_BACKUP_DIR
    assert snaps[0].parent == local          # snapshot no disco do sistema
    assert [p.parent for p in gz_calls] == [local]  # gzip uma vez só, no SSD
    assert sorted(p.parent for p in copy_calls) == sorted(v / "_db_backups" for v in vols)
    assert res["kept_local"] is False and len(res["files"]) == 2
    assert list(local.iterdir()) == []       # movido: nada fica no SSD


def test_sem_hdd_fica_no_disco_principal_e_sai_quando_voltam(env, monkeypatch):
    src, vols, Session = env
    local = db_backup.SYSTEM_BACKUP_DIR
    monkeypatch.setattr(db_backup, "healthy_volumes", lambda: [])

    res = db_backup.run_db_backup()

    assert res["kept_local"] is True
    kept = [p.name for p in local.iterdir()]
    assert len(kept) == 1 and kept[0].endswith(".db.gz")
    assert res["files"] == [str(local / kept[0])]
    job = _job(Session)
    assert job.status == "done"
    assert "nenhum disco de backup disponível" in job.summary

    # Os discos voltam: a próxima execução grava neles e limpa o SSD.
    monkeypatch.setattr(db_backup, "healthy_volumes", lambda: list(vols))
    time.sleep(1.1)  # timestamp do nome com resolução de segundo
    res = db_backup.run_db_backup()
    assert res["kept_local"] is False and len(res["files"]) == 2
    assert list(local.iterdir()) == []
    for vol in vols:
        assert len(_listing(vol)) == 1


def test_sem_hdd_rotaciona_no_disco_principal(env, monkeypatch):
    src, _, _ = env
    local = db_backup.SYSTEM_BACKUP_DIR
    local.mkdir()
    for d in ("20250101", "20250102", "20250103"):
        (local / f"nestvault_db_{d}_010000.db.gz").write_bytes(b"x")
    monkeypatch.setattr(db_backup, "healthy_volumes", lambda: [])
    monkeypatch.setattr(db_backup, "DB_BACKUP_RETENTION", 2)

    db_backup.run_db_backup()

    names = sorted(p.name for p in local.iterdir())
    assert len(names) == 2 and names[0] == "nestvault_db_20250103_010000.db.gz"


def test_disco_principal_sem_espaco_usa_o_primeiro_hdd(env, monkeypatch):
    src, vols, _ = env
    local = db_backup.SYSTEM_BACKUP_DIR
    monkeypatch.setattr(
        db_backup.shutil, "disk_usage",
        lambda p: _DU(10 ** 12, 10 ** 12, 0) if str(p) == str(local) else _DU(10 ** 12, 0, 10 ** 12),
    )
    snaps = []
    orig = db_backup._backup_sqlite
    monkeypatch.setattr(db_backup, "_backup_sqlite", lambda d: (snaps.append(d), orig(d))[1])

    res = db_backup.run_db_backup()

    assert snaps[0].parent == vols[0] / "_db_backups"
    assert len(res["files"]) == 2
    for vol in vols:
        assert len(_listing(vol)) == 1
    assert list(local.iterdir()) == []


def test_postgres_tambem_gera_uma_vez_e_copia(env, monkeypatch):
    src, vols, Session = env
    monkeypatch.setattr(db_backup, "DATABASE_URL", "postgresql://u@h/db")
    monkeypatch.setattr(db_backup, "_estimate_db_size", lambda: 1000)
    dumps = []

    def fake_pg_dump(dest):
        dumps.append(dest)
        dest.write_bytes(b"PGDMP fake")

    monkeypatch.setattr(db_backup, "_backup_postgres", fake_pg_dump)
    res = db_backup.run_db_backup()

    assert len(dumps) == 1 and dumps[0].parent == db_backup.SYSTEM_BACKUP_DIR
    assert res["db_type"] == "postgresql" and len(res["files"]) == 2
    for vol in vols:
        names = _listing(vol)
        assert len(names) == 1 and names[0].endswith(".dump")
        assert (vol / "_db_backups" / names[0]).read_bytes() == b"PGDMP fake"
    assert list((db_backup.SYSTEM_BACKUP_DIR).iterdir()) == []
    assert _job(Session).status == "done"


def test_banco_num_hd_gera_no_disco_do_sistema(env, tmp_path, monkeypatch):
    """database.path num HD (ex.: /mnt/hd-externo/backup.db): o backup é gerado
    primeiro no disco do sistema, não ao lado do banco, e só depois vai aos HDDs."""
    src, vols, _ = env
    hd = tmp_path / "hd-externo"
    hd.mkdir()
    on_hd = hd / "backup.db"
    src.rename(on_hd)
    monkeypatch.setattr(db_backup, "DB_PATH", on_hd)
    snaps = []
    orig = db_backup._backup_sqlite
    monkeypatch.setattr(db_backup, "_backup_sqlite", lambda d: (snaps.append(d), orig(d))[1])

    res = db_backup.run_db_backup()

    assert snaps[0].parent == db_backup.SYSTEM_BACKUP_DIR
    assert not (hd / "_db_backups").exists()
    assert len(res["files"]) == 2
    assert list(db_backup.SYSTEM_BACKUP_DIR.iterdir()) == []

"""Limite de parâmetros do SQLite em IN (...) (v10.6.1).

`col.in_(lista)` vira um `?` por item, e o SQLite aceita no máximo 32766
(SQLITE_MAX_VARIABLE_NUMBER); passou disso, "too many SQL variables". Quatro
pontos montavam listas proporcionais ao acervo: o resumo de disco por backup, a
limpeza de órfãos, a re-replicação e a limpeza de cópias excedentes.

Em vez de criar 33 mil linhas, os testes baixam o limite REAL da conexão com
setlimit() logo antes da chamada e usam um IN_CHUNK menor que ele — o mesmo
erro do SQLite, com ~40 arquivos.
"""
import sqlite3
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

import database as db_mod
import main as m
import nightly_cleanup
import storage as storage_mod

from test_replication import _mk_client, _upload

_LIMIT = 30      # parâmetros por statement aceitos pela conexão
_CHUNK = 10      # IN_CHUNK usado no teste: abaixo do limite, com folga
_N = 40          # arquivos: acima do limite


@contextmanager
def sqlite_variable_limit(n):
    """Toda conexão SQLite nova aceita no máximo n parâmetros por statement."""
    def _on_connect(dbapi_conn, _):
        dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, n)

    event.listen(Engine, "connect", _on_connect)
    try:
        yield
    finally:
        event.remove(Engine, "connect", _on_connect)


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    monkeypatch.setattr(db_mod, "IN_CHUNK", _CHUNK, raising=False)


def _vols(tmp_path):
    v1 = tmp_path / "v1"; v1.mkdir()
    v2 = tmp_path / "v2"; v2.mkdir()
    return [v1, v2]


def _seed(c, n=_N, label="b1"):
    c.post("/backups", json={"label": label})
    c.post("/backups/b1/versions", json={"version_key": "v1"})
    return [_upload(c, label, "v1", f"/f{i}.txt", f"conteudo {i}".encode())["sha256"]
            for i in range(n)]


def test_limite_do_sqlite_e_real():
    """Sanidade do mecanismo: sem lotes, a conexão limitada recusa o IN grande."""
    conn = sqlite3.connect(":memory:")
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _LIMIT)
    conn.execute("CREATE TABLE t (s TEXT)")
    with pytest.raises(sqlite3.OperationalError, match="too many SQL variables"):
        conn.execute(f"SELECT * FROM t WHERE s IN ({','.join('?' * _N)})", [str(i) for i in range(_N)])


def test_disk_summary_com_muitos_arquivos(tmp_path, monkeypatch):
    for c in _mk_client(monkeypatch, _vols(tmp_path), replication_factor=2):
        _seed(c)
        c.patch("/backups/b1/versions/v1", json={"status": "done"})
        with sqlite_variable_limit(_LIMIT):
            r = c.get("/backups/disk-summary")
        assert r.status_code == 200, r.text
        entries = r.json()["b1"]
        assert len(entries) == 2
        assert all(e["file_count"] == _N for e in entries)


def test_limpeza_de_orfaos_com_muitos_conteudos(tmp_path, monkeypatch):
    vols = _vols(tmp_path)
    for c in _mk_client(monkeypatch, vols, replication_factor=2):
        shas = _seed(c)
        db = m.SessionLocal()
        try:
            db.query(db_mod.VersionFile).delete()
            db.commit()
            with sqlite_variable_limit(_LIMIT):
                removed, _ = nightly_cleanup._cleanup_orphan_contents(db)
            assert removed == _N
            assert db.query(db_mod.FileContent).count() == 0
            assert db.query(db_mod.FileContentCopy).count() == 0
        finally:
            db.close()
        for v in vols:
            for sha in shas:
                assert not (v / "_content" / sha[:2] / sha).exists()


def test_rereplicate_all_com_muitos_conteudos(tmp_path, monkeypatch):
    vols = _vols(tmp_path)
    for c in _mk_client(monkeypatch, vols, replication_factor=1):
        shas = _seed(c)
        monkeypatch.setattr(storage_mod, "REPLICATION_FACTOR", 2)
        db = m.SessionLocal()
        try:
            with sqlite_variable_limit(_LIMIT):
                replicated, skipped = storage_mod.rereplicate_all(db)
        finally:
            db.close()
        assert (replicated, skipped) == (_N, 0)
        for sha in shas:
            assert all((v / "_content" / sha[:2] / sha).exists() for v in vols)


def test_cleanup_excess_com_muitos_conteudos(tmp_path, monkeypatch):
    vols = _vols(tmp_path)
    for c in _mk_client(monkeypatch, vols, replication_factor=2):
        _seed(c)
        monkeypatch.setattr(storage_mod, "REPLICATION_FACTOR", 1)
        db = m.SessionLocal()
        try:
            with sqlite_variable_limit(_LIMIT):
                removed = storage_mod.cleanup_excess_copies(db)
            db.commit()
            assert removed == _N
            assert db.query(db_mod.FileContentCopy).count() == _N
        finally:
            db.close()


def test_chunked_preserva_ordem_e_cobre_tudo():
    items = list(range(23))
    chunks = list(db_mod.chunked(items))
    assert [len(ch) for ch in chunks] == [10, 10, 3]
    assert [x for ch in chunks for x in ch] == items
    assert list(db_mod.chunked([])) == []
    assert [len(ch) for ch in db_mod.chunked(items, 5)] == [5, 5, 5, 5, 3]

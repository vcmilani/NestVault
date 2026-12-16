"""rclone no SSD cache e contingência com os discos fora do ar (v10.6.0).

Cenário real: depois de uma queda de energia os HDDs ficam com o LUKS travado
até alguém desbloquear, mas o servidor sobe a partir do SSD. Os jobs rclone
devem gravar no SSD cache (ignorando ssd_cache.max_gb enquanto nenhum HDD está
disponível) e a fila SSD → HDD deve esperar os discos sem queimar tentativas.
"""
import os
from types import SimpleNamespace

import pytest

import cloud.rclone_runner as rr
import database as db_mod
import storage as storage_mod
from database import BackupVersion, FileContent, FileContentCopy, SsdCachePendingMove

from test_rclone_walk import session_factory, _make_job  # noqa: F401 — reaproveita os fixtures
from test_rclone_fast_strategy import _fe, _install_fast_mocks


@pytest.fixture
def ssd(tmp_path, monkeypatch, session_factory):
    d = tmp_path / "ssd"
    (d / "_content").mkdir(parents=True)
    monkeypatch.setattr(storage_mod, "SSD_CACHE_ENABLED", True)
    monkeypatch.setattr(storage_mod, "SSD_CACHE_DIR", d)
    monkeypatch.setattr(storage_mod, "SSD_CACHE_MAX_GB", 20.0)
    monkeypatch.setattr(storage_mod, "_degraded_volumes", set())
    # ssd_cache_write_dir importa SessionLocal de database
    monkeypatch.setattr(db_mod, "SessionLocal", session_factory)
    return d


def _hdd(Session):
    return storage_mod.STORAGE_VOLUMES[0]


def _rows(Session, model):
    db = Session()
    try:
        return db.query(model).all()
    finally:
        db.close()


def _version(Session):
    db = Session()
    try:
        return db.query(BackupVersion).filter(BackupVersion.backup_label == "fotos").first()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_rclone_grava_no_ssd_com_pendencia_de_move(session_factory, ssd, monkeypatch):
    Session = session_factory
    jid = _make_job(Session)
    _install_fast_mocks(monkeypatch, files=[_fe("a/1.jpg"), _fe("a/2.jpg", size=10)])

    await rr.run_rclone_backup_job(jid)

    assert _version(Session).status == "done"
    fcs = _rows(Session, FileContent)
    assert fcs and all(fc.stored_at.startswith(str(ssd)) for fc in fcs)
    copies = _rows(Session, FileContentCopy)
    assert {c.volume_path for c in copies} == {str(ssd)}  # nada no HDD ainda
    moves = _rows(Session, SsdCachePendingMove)
    assert {m.sha256 for m in moves} == {fc.sha256 for fc in fcs}
    assert all(m.dest_volume == str(_hdd(Session)) for m in moves)
    assert not list((_hdd(Session)).glob("_rclone_*"))  # staging não tocou o HDD


@pytest.mark.asyncio
async def test_rclone_com_discos_fora_ignora_teto_do_cache(session_factory, ssd, monkeypatch):
    Session = session_factory
    hdd = _hdd(Session)
    monkeypatch.setattr(storage_mod, "_degraded_volumes", {hdd})
    monkeypatch.setattr(storage_mod, "SSD_CACHE_MAX_GB", 0.0)  # teto já estourado
    jid = _make_job(Session)
    _install_fast_mocks(monkeypatch, files=[_fe("a/1.jpg")])

    await rr.run_rclone_backup_job(jid)

    assert _version(Session).status == "done"
    (move,) = _rows(Session, SsdCachePendingMove)
    assert move.dest_volume == str(hdd)  # destino provisório, reescolhido no move
    assert os.path.exists(move.ssd_path)


@pytest.mark.asyncio
async def test_rclone_com_discos_fora_e_ssd_sem_espaco_falha(session_factory, ssd, monkeypatch):
    Session = session_factory
    monkeypatch.setattr(storage_mod, "_degraded_volumes", {_hdd(Session)})
    monkeypatch.setattr(storage_mod, "STORAGE_FALLBACK_THRESHOLD_GB", 1000.0)  # SSD "cheio"
    jid = _make_job(Session)
    _install_fast_mocks(monkeypatch, files=[_fe("a/1.jpg")])

    await rr.run_rclone_backup_job(jid)

    db = Session()
    try:
        job = db.get(db_mod.RcloneBackupJob, jid)
        assert job.last_run_status == "error"
        assert "Discos de backup indisponíveis" in (job.last_run_message or "")
    finally:
        db.close()
    assert not _rows(Session, FileContent)


def _pending_on_ssd(Session, ssd, hdd, content=b"x" * 10):
    import hashlib
    sha = hashlib.sha256(content).hexdigest()
    p = ssd / "_content" / sha[:2] / sha
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    db = Session()
    db.add(FileContent(sha256=sha, stored_at=str(p), size=len(content), encrypted=False))
    db.flush()
    storage_mod.register_ssd_cached_content(db, sha, p, None)
    db.commit()
    db.close()
    return sha, p


def test_move_com_disco_fora_nao_gasta_tentativa_e_conclui_quando_volta(session_factory, ssd, monkeypatch):
    Session = session_factory
    hdd = _hdd(Session)
    sha, p = _pending_on_ssd(Session, ssd, hdd)
    monkeypatch.setattr(storage_mod, "_degraded_volumes", {hdd})
    real_usage = storage_mod.shutil.disk_usage

    def usage(path):
        if str(path).startswith(str(hdd)):
            raise OSError("travado")
        return real_usage(path)
    monkeypatch.setattr(storage_mod.shutil, "disk_usage", usage)

    db = Session()
    for _ in range(storage_mod.MAX_SSD_MOVE_RETRIES + 2):
        assert storage_mod.process_ssd_pending_moves(db) == (0, [])
    (move,) = db.query(SsdCachePendingMove).all()
    assert move.retry_count == 0  # não estacionou
    db.close()

    # Disco volta
    monkeypatch.setattr(storage_mod.shutil, "disk_usage", real_usage)
    storage_mod._degraded_volumes.clear()
    db = Session()
    done, moved = storage_mod.process_ssd_pending_moves(db)
    assert (done, moved) == (1, [sha])
    assert not p.exists()
    copy = db.query(FileContentCopy).filter_by(sha256=sha).one()
    assert copy.volume_path == str(hdd)
    db.close()


def test_require_mount_volume_no_rootfs_fica_degraded_sem_mkdir(tmp_path, monkeypatch):
    vol = tmp_path / "mnt" / "disk1" / "backups"
    monkeypatch.setattr(storage_mod, "STORAGE_VOLUMES", [vol])
    monkeypatch.setattr(storage_mod, "REQUIRE_MOUNT", True)
    monkeypatch.setattr(storage_mod, "_degraded_volumes", set())
    monkeypatch.setattr(storage_mod, "SSD_CACHE_DIR", None)

    storage_mod._init_volumes()
    assert not vol.exists()  # não recriou o mountpoint no rootfs
    assert vol in storage_mod._degraded_volumes

    # Existe, mas no mesmo dispositivo de / → continua fora do ar
    vol.mkdir(parents=True)
    real_stat = os.stat
    root_dev = real_stat("/").st_dev
    monkeypatch.setattr(storage_mod.os, "stat",
                        lambda p, *a, **k: SimpleNamespace(st_dev=root_dev) if str(p) == str(vol)
                        else real_stat(p, *a, **k))
    assert not storage_mod._volume_mounted(vol)
    assert storage_mod.safe_disk_usage(vol) is None

    # "Montado": dispositivo próprio → volta e entra em _recovered_volumes
    monkeypatch.setattr(storage_mod.os, "stat",
                        lambda p, *a, **k: SimpleNamespace(st_dev=root_dev + 1) if str(p) == str(vol)
                        else real_stat(p, *a, **k))
    assert storage_mod._volume_mounted(vol)
    assert storage_mod.safe_disk_usage(vol) is not None
    assert vol in storage_mod.drain_recovered_volumes()


def test_dedup_confia_em_copia_de_disco_fora_so_quando_pedido(tmp_path, monkeypatch, session_factory):
    Session = session_factory
    hdd = _hdd(Session)
    ssd_dir = tmp_path / "ssd"
    ssd_dir.mkdir()
    monkeypatch.setattr(storage_mod, "_degraded_volumes", {hdd})
    monkeypatch.setattr(storage_mod, "encryption_key", None)
    import hashlib
    content = b"y" * 10
    sha = hashlib.sha256(content).hexdigest()
    db = Session()
    fc = FileContent(sha256=sha, stored_at=str(hdd / "_content" / sha[:2] / sha), size=10, encrypted=False)
    db.add(fc)
    db.add(FileContentCopy(sha256=sha, stored_at=fc.stored_at, volume_path=str(hdd)))
    db.commit()

    tmp = ssd_dir / "t1"
    tmp.write_bytes(content)
    assert storage_mod.dedup_or_repair(db, fc, tmp, ssd_dir, "t", trust_degraded=True) is None
    assert not tmp.exists()
    assert db.query(FileContentCopy).count() == 1

    tmp.write_bytes(content)
    dest = storage_mod.dedup_or_repair(db, fc, tmp, ssd_dir, "t")  # padrão: repara
    assert dest is not None and dest.exists()
    db.close()


def test_should_process_ssd_moves_espera_disco_e_drena_ao_voltar(session_factory, ssd, monkeypatch):
    import main as m
    Session = session_factory
    hdd = _hdd(Session)
    monkeypatch.setattr(m, "seconds_since_backup_activity", lambda: 0.0)  # backup recente
    monkeypatch.setattr(storage_mod, "SSD_CACHE_IDLE_DELAY_MINUTES", 5.0)
    db = Session()
    try:
        monkeypatch.setattr(storage_mod, "_degraded_volumes", {hdd})
        assert m._should_process_ssd_moves(db) is False
        storage_mod._degraded_volumes.clear()
        assert m._should_process_ssd_moves(db) is False  # idle delay ainda vale
        storage_mod.drain_requested.set()
        assert m._should_process_ssd_moves(db) is True
    finally:
        storage_mod.drain_requested.clear()
        db.close()

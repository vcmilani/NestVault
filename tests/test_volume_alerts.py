"""Alerta de disco inacessível (v10.7.0): disco USB que cai e continua montado."""
import errno
import os
import threading
from collections import namedtuple

import pytest

import database as db_mod
import notify
import storage
import volume_alerts
from database import FileContent, FileContentCopy
from conftest import _make_engine
from sqlalchemy.orm import sessionmaker

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
OK = DiskUsage(200 * 1024 ** 3, 100 * 1024 ** 3, 100 * 1024 ** 3)
SHA = "ab" + "0" * 62


@pytest.fixture
def vols(tmp_path, monkeypatch):
    """Dois discos saudáveis; `usage[v]` troca o que o statvfs responde."""
    vs = [tmp_path / "hd1", tmp_path / "hd2"]
    for v in vs:
        v.mkdir()
    usage = {}
    monkeypatch.setattr(storage, "STORAGE_VOLUMES", vs)
    monkeypatch.setattr(storage, "REQUIRE_MOUNT", False)
    monkeypatch.setattr(storage, "_SYS_DEV_BLOCK", tmp_path / "sem-sysfs")
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda p: usage.get(p, OK))
    engine = _make_engine(tmp_path / "t.db")
    db_mod.Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    vs_usage = namedtuple("Vols", ["a", "b", "usage"])(*vs, usage)
    yield vs_usage
    engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    msgs = []
    monkeypatch.setattr(notify, "send_sync", lambda text, **kw: msgs.append(text) or True)
    return msgs


def _fail_probe(monkeypatch, *bad):
    real = storage.probe_volume
    monkeypatch.setattr(storage, "probe_volume",
                        lambda v: "Input/output error" if v in bad else real(v))


def _register(vol, write=True):
    db = db_mod.SessionLocal()
    path = vol / "_content" / SHA[:2] / SHA
    db.add(FileContent(sha256=SHA, stored_at=str(path), size=4, encrypted=False))
    db.add(FileContentCopy(sha256=SHA, stored_at=str(path), volume_path=str(vol)))
    db.commit()
    db.close()
    if write:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"data")
    return path


# -- detecção ------------------------------------------------------------------

def test_total_zero_tira_de_uso_e_leitura_boa_nao_devolve(vols):
    vols.usage[vols.a] = DiskUsage(0, 0, 0)
    assert storage.safe_disk_usage(vols.a) is None
    assert storage.healthy_volumes() == [vols.b]
    vols.usage.clear()
    assert storage.safe_disk_usage(vols.a) is None  # só o teste de gravação devolve
    storage.check_volumes_once()
    assert storage.healthy_volumes() == [vols.a, vols.b]
    assert storage.drain_recovered_volumes() == [vols.a]


@pytest.mark.parametrize("err", [errno.EIO, errno.EROFS])
def test_erro_na_replica_aciona_teste_e_avisa_uma_vez(vols, sent, monkeypatch, err):
    src = _register(vols.a)

    def boom(_src, _dst):
        raise OSError(err, os.strerror(err))
    monkeypatch.setattr(storage, "_copy_with_sha256", boom)
    monkeypatch.setattr(storage, "REPLICATION_FACTOR", 2)
    db = db_mod.SessionLocal()
    assert storage.ensure_replicas(SHA, src, db) == 0
    db.close()
    assert storage._io_error_pending.is_set()

    _fail_probe(monkeypatch, vols.b)
    for _ in range(3):
        storage.check_volumes_once(probe_all=True)
        volume_alerts.check()
    assert storage.healthy_volumes() == [vols.a]
    assert len(sent) == 1
    assert str(vols.b) in sent[0] and str(vols.a) not in sent[0]
    assert "1 de 2" in sent[0]


def test_erro_da_origem_nao_derruba_disco_que_grava(vols, sent):
    storage.note_io_error(OSError(errno.EIO, "x"))
    storage.check_volumes_once(probe_all=True)
    assert storage.healthy_volumes() == [vols.a, vols.b]
    assert volume_alerts.check()["alerted"] == [] and sent == []
    assert list(vols.a.iterdir()) == []  # o teste não deixa resto


@pytest.mark.parametrize("exc", [OSError(errno.ENOSPC, "cheio"), ConnectionResetError(), ValueError()])
def test_erros_que_nao_sao_do_disco_nao_acionam(exc):
    storage.note_io_error(exc)
    assert not storage._io_error_pending.is_set()


def test_disco_cheio_nao_e_inacessivel(vols, monkeypatch):
    def full(*a, **k):
        raise OSError(errno.ENOSPC, "cheio")
    monkeypatch.setattr(storage.tempfile, "mkstemp", full)
    assert storage.probe_volume(vols.a) is None


def test_checagem_periodica_nao_grava_em_disco_saudavel(vols, monkeypatch):
    probed = []
    monkeypatch.setattr(storage, "probe_volume", lambda v: probed.append(v))
    storage.check_volumes_once()
    assert probed == []
    storage.check_volumes_once(probe_all=True)
    assert sorted(probed) == [vols.a, vols.b]


def test_disco_travado_conta_como_fora_e_nao_empilha_testes(vols, monkeypatch):
    release, calls = threading.Event(), []

    def hang(v):
        if v == vols.a:
            calls.append(v)
            release.wait(30)
    monkeypatch.setattr(storage, "probe_volume", hang)
    monkeypatch.setattr(storage, "VOLUME_CHECK_TIMEOUT", 0.3)
    try:
        storage.check_volumes_once(probe_all=True)
        storage.check_volumes_once(probe_all=True)
        assert storage.healthy_volumes() == [vols.b]
        assert "não respondeu" in storage.down_volumes()[vols.a]
        assert calls == [vols.a]
    finally:
        release.set()
        storage._check_threads[vols.a].join(5)
    storage.check_volumes_once()
    assert storage.healthy_volumes() == [vols.a, vols.b]


def test_block_device_gone_no_sysfs(tmp_path):
    sda = tmp_path / "sda1"
    dm = tmp_path / "dm-0"
    (dm / "dm").mkdir(parents=True)
    (dm / "slaves").mkdir()
    sda.mkdir()
    (dm / "slaves" / "sda1").symlink_to(sda)
    assert not storage._block_device_gone(sda)
    assert not storage._block_device_gone(dm)
    sda.rmdir()  # disco USB caiu; o mapeamento LUKS continua lá
    assert storage._block_device_gone(sda)
    assert storage._block_device_gone(dm)
    (dm / "slaves" / "sda1").unlink()
    assert storage._block_device_gone(dm)


def test_disco_sumido_e_detectado_sem_nenhuma_copia(vols, sent, monkeypatch):
    monkeypatch.setattr(storage, "_device_gone", lambda v: v == vols.a)
    storage.check_volumes_once()
    assert volume_alerts.check()["alerted"] == [vols.a]
    assert "sumiu" in sent[0]


# -- volta ---------------------------------------------------------------------

def test_pasta_vazia_depois_do_umount_nao_conta_como_volta(vols, sent):
    path = _register(vols.a, write=False)
    vols.usage[vols.a] = DiskUsage(0, 0, 0)
    storage.check_volumes_once()
    volume_alerts.check()
    vols.usage.clear()  # umount: o caminho agora é uma pasta vazia no disco do sistema

    storage.check_volumes_once()
    assert volume_alerts.check()["recovered"] == []
    assert storage.healthy_volumes() == [vols.b]

    path.parent.mkdir(parents=True)  # mount: o conteúdo reaparece
    path.write_bytes(b"data")
    storage.check_volumes_once()
    assert volume_alerts.check()["recovered"] == [vols.a]
    assert storage.drain_recovered_volumes() == [vols.a]
    assert len(sent) == 2 and "de volta" in sent[1]
    assert volume_alerts.check() == {"alerted": [], "recovered": []}


# -- envio ---------------------------------------------------------------------

def test_discos_que_caem_juntos_saem_numa_mensagem(vols, sent):
    vols.usage.update({vols.a: DiskUsage(0, 0, 0), vols.b: DiskUsage(0, 0, 0)})
    storage.check_volumes_once()
    volume_alerts.check()
    assert len(sent) == 1
    assert str(vols.a) in sent[0] and str(vols.b) in sent[0]
    assert "Nenhum disco" in sent[0]


def test_envio_que_falha_e_repetido(vols, monkeypatch):
    results, calls = [False, True], []
    monkeypatch.setattr(notify, "is_configured", lambda: True)
    monkeypatch.setattr(notify, "send_sync", lambda t, **k: calls.append(t) or results.pop(0))
    vols.usage[vols.a] = DiskUsage(0, 0, 0)
    storage.check_volumes_once()
    assert volume_alerts.check()["alerted"] == []
    assert volume_alerts.check()["alerted"] == [vols.a]
    volume_alerts.check()
    assert len(calls) == 2


def test_sem_telegram_nao_repete(vols, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "is_configured", lambda: False)
    monkeypatch.setattr(notify, "send_sync", lambda t, **k: calls.append(t) and False)
    vols.usage[vols.a] = DiskUsage(0, 0, 0)
    storage.check_volumes_once()
    volume_alerts.check()
    volume_alerts.check()
    assert len(calls) == 1


# -- monitor -------------------------------------------------------------------

def test_monitor_acorda_com_erro_de_copia(vols, sent, monkeypatch):
    import asyncio
    sleeps = []
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        sleeps.append(s)
        await real_sleep(0.01)
    _fail_probe(monkeypatch, vols.b)
    storage.note_io_error(OSError(errno.EIO, "x"))

    async def run():
        monkeypatch.setattr(storage.asyncio, "sleep", fast_sleep)
        task = asyncio.create_task(storage.volume_health_monitor())
        for _ in range(500):
            if sent:
                break
            await real_sleep(0.01)
        task.cancel()
    asyncio.run(run())
    assert len(sent) == 1 and str(vols.b) in sent[0]
    assert sleeps[0] == 5
    assert not storage._io_error_pending.is_set()

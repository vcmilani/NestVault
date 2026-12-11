"""Pastas excluídas por job rclone (ex.: pasta compartilhada que o iCloud recusa
listar com HTTP 400 e deixava o job sempre PARTIAL)."""
import json

import pytest

import cloud.rclone_runner as rr
from database import RcloneBackupJob

from test_rclone_walk import session_factory, _make_job, _install_tree, _fe  # noqa: F401
from test_rclone_fast_strategy import _get_version


# -- API ----------------------------------------------------------------------

def test_api_grava_normaliza_e_devolve_exclusoes(client):
    r = client.post("/rclone/jobs", json={
        "remote_name": "icloud", "display_name": "Arquivos", "target_label": "drive",
        "exclude_paths": [" /Compartilhada/ ", "", "Compartilhada", "Docs/Velhos"],
    })
    assert r.status_code == 201, r.text
    job = r.json()
    assert job["exclude_paths"] == ["Compartilhada", "Docs/Velhos"]

    r = client.patch(f"/rclone/jobs/{job['id']}", json={"exclude_paths": ["Outra"]})
    assert r.json()["exclude_paths"] == ["Outra"]
    # PATCH sem o campo não mexe nas exclusões
    r = client.patch(f"/rclone/jobs/{job['id']}", json={"display_name": "X"})
    assert r.json()["exclude_paths"] == ["Outra"]
    # lista vazia limpa
    r = client.patch(f"/rclone/jobs/{job['id']}", json={"exclude_paths": []})
    assert r.json()["exclude_paths"] == []


# -- Flags e filtro -----------------------------------------------------------

def test_exclude_flags_ancoradas_e_com_escape():
    assert rr._exclude_flags(["Pasta [1]", "a/b*"]) == [
        "--exclude", "/Pasta \\[1\\]/**",
        "--exclude", "/a/b\\*/**",
    ]


def test_is_excluded_so_casa_a_pasta_inteira():
    ex = ["Compartilhada"]
    assert rr._is_excluded("Compartilhada", ex)
    assert rr._is_excluded("Compartilhada/x.txt", ex)
    assert not rr._is_excluded("Compartilhada2/x.txt", ex)


@pytest.mark.asyncio
async def test_listagem_recursiva_passa_flags_e_filtra(monkeypatch):
    calls = []
    listing = [
        {"Path": "ok.txt", "Size": 1, "ModTime": "2026-01-01T00:00:00Z", "IsDir": False},
        {"Path": "Compartilhada/x.txt", "Size": 1, "ModTime": "2026-01-01T00:00:00Z", "IsDir": False},
    ]

    async def fake(*args, **kw):
        calls.append(args)
        return json.dumps(listing).encode(), b"", 0

    monkeypatch.setattr(rr, "_run_lsjson", fake)
    files = await rr.list_files_recursive("icloud", "", excludes=["Compartilhada"])
    assert [f.path for f in files] == ["ok.txt"]
    args = calls[0]
    i = args.index("/Compartilhada/**")
    assert args[i - 1] == "--exclude"


# -- Estratégias ---------------------------------------------------------------

def _set_excludes(Session, jid, paths):
    db = Session()
    try:
        db.get(RcloneBackupJob, jid).exclude_paths = json.dumps(paths)
        db.commit()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_walk_nao_lista_pasta_excluida_e_fecha_done(session_factory, monkeypatch):
    Session = session_factory
    jid = _make_job(Session)
    _set_excludes(Session, jid, ["Compartilhada"])
    tree = {
        "": ([_fe("raiz.jpg")], ["Minha", "Compartilhada"]),
        "Minha": ([_fe("Minha/a.jpg")], []),
        "Compartilhada": ([_fe("Compartilhada/b.jpg")], []),
    }
    downloaded = []
    _install_tree(monkeypatch, tree, downloaded, fail_dirs={"Compartilhada"})
    listed = []
    orig_list = rr.list_dir_one_level

    async def spy(remote_name, remote_path, rel_dir, **kw):
        listed.append(rel_dir)
        return await orig_list(remote_name, remote_path, rel_dir, **kw)

    monkeypatch.setattr(rr, "list_dir_one_level", spy)

    await rr.run_rclone_backup_job(jid)

    assert "Compartilhada" not in listed
    assert sorted(downloaded) == ["Minha/a.jpg", "raiz.jpg"]
    assert _get_version(Session, "fotos").status == "done"


@pytest.mark.asyncio
async def test_fast_strategy_repassa_exclusoes(session_factory, monkeypatch):
    Session = session_factory
    jid = _make_job(Session, strategy="fast")
    _set_excludes(Session, jid, ["Compartilhada"])
    seen = {}

    async def fake_cfg(remote_name):
        return {"type": "iclouddrive"}

    async def fake_list(remote_name, remote_path, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(rr, "_remote_config", fake_cfg)
    monkeypatch.setattr(rr, "list_files_recursive", fake_list)

    await rr.run_rclone_backup_job(jid)
    assert seen["excludes"] == ["Compartilhada"]

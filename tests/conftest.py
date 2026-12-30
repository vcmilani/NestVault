import os
import shutil
import tempfile
from collections import namedtuple
from pathlib import Path

# config.py carrega o arquivo no import e, se ele não existir, o cria a partir
# do ambiente. Aponta para um diretório descartável ANTES de importar qualquer
# módulo do servidor, senão a suíte escreveria/leria o server/config.json real.
_CONFIG_TMPDIR = tempfile.mkdtemp(prefix="nestvault-test-config-")
os.environ["NESTVAULT_CONFIG"] = str(Path(_CONFIG_TMPDIR) / "config.json")
# ...e limpa as variáveis legadas, senão o shell do dev (com TELEGRAM_BOT_TOKEN,
# STORAGE_DIRS etc. exportados) semearia a config e a suíte deixaria de ser
# determinística.
for _legacy in ("STORAGE_DIRS", "STORAGE_DIR", "REPLICATION_FACTOR",
                "STORAGE_FALLBACK_THRESHOLD_GB", "ENCRYPTION_ENABLED", "ENCRYPTION_KEY",
                "SSD_CACHE_ENABLED", "SSD_CACHE_DIR", "SSD_CACHE_MAX_GB",
                "DATABASE_URL", "DB_PATH", "DB_BACKUP_ENABLED", "DB_BACKUP_RETENTION",
                "DB_BACKUP_HOUR", "DB_BACKUP_MINUTE", "DIGEST_HOUR",
                "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ANTHROPIC_API_KEY",
                "OLLAMA_URL", "OLLAMA_MODEL", "RCLONE_CONFIG"):
    os.environ.pop(_legacy, None)
# ...e o banco "padrão" (database.path) vira um arquivo descartável. O engine de
# database.py nasce no import apontando para ./backup.db; uma thread de fundo que
# sobreviva ao teste (depois que o monkeypatch devolveu o SessionLocal original)
# abria o banco de desenvolvimento do repositório e deixava -wal/-shm na raiz.
os.environ["DB_PATH"] = str(Path(_CONFIG_TMPDIR) / "stray.db")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

import auth as auth_mod
import notify
import cloud_replicas as cloud_replicas_mod
import config as config_mod
import database as db_mod
import main as m
import volume_alerts
import quota as quota_mod
import smart as smart_mod
import storage as storage_mod
import sysmetrics
from cloud_ui import media as cloud_media
import stats_panels
import version_summary
from cloud_ui import tree as cloud_tree

# O indexador de fotos rodaria num thread paralelo aos testes, disputando o banco;
# os testes de fotos chamam indexer.run_once() de forma síncrona.
cloud_media.AUTOSTART = False
version_summary.AUTOSTART = False  # idem: o resumo é feito inline pelas stats nos testes
stats_panels.SYNC = True           # painéis globais calculados no request, sem thread

ADMIN_KEY = "testkey"

_DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
_FAKE_FREE_BYTES = 100 * 1024 ** 3  # bem acima de STORAGE_FALLBACK_THRESHOLD_GB


def _fake_ample_disk_usage(path):
    """shutil.disk_usage sempre reporta espaço livre de sobra.

    Sem isso, os testes ficam reféns do espaço livre real do host/tmpfs rodando
    a suíte: se cair abaixo de STORAGE_FALLBACK_THRESHOLD_GB (10 GB), o auto-cleanup
    e o fallback de "último recurso" disparam durante uploads normais, quebrando
    testes que não têm nada a ver com a lógica de threshold de storage.
    """
    return _DiskUsage(total=200 * 1024 ** 3, used=100 * 1024 ** 3, free=_FAKE_FREE_BYTES)


def _make_engine(db_path):
    """Banco de teste em arquivo, uma conexão por sessão — como em produção.

    Era ":memory:" com StaticPool, o que faz TODAS as sessões compartilharem uma
    única conexão. Com o app rodando em outra thread (TestClient) isso vira uma
    corrida real: o `db.close()` de uma sessão devolve a conexão ao pool, que emite
    ROLLBACK, e esse rollback descarta a transação ainda aberta de outra sessão. Os
    testes de run_nightly_cleanup falhavam ~10% das vezes por isso — a limpeza
    logava "1 versão removida" e a linha continuava no banco.
    """
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 60},
        poolclass=NullPool,
    )

    # Mesmos PRAGMAs de database.py: WAL (leitura não bloqueia escrita) e FKs
    # enforçadas, para que os testes exerçam as mesmas regras que a produção.
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


@pytest.fixture(autouse=True)
def reset_degraded_volumes():
    _clear_volume_state()
    _reset_module_caches()
    yield
    _wait_background_stats_refresh()
    _clear_volume_state()
    _reset_module_caches()


def _clear_volume_state():
    m._degraded_volumes.clear()
    storage_mod._io_failed.clear()
    storage_mod._down_reason.clear()
    storage_mod._recovered_volumes.clear()
    storage_mod._check_threads.clear()
    storage_mod._io_error_pending.clear()
    volume_alerts._alerted.clear()
    notify._queue = []  # [] e não None: não lê o arquivo de um teste anterior


def _wait_background_stats_refresh():
    """Espera o recálculo de stats disparado pelo lifespan terminar.

    Todo startup do app (main.py, lifespan) chama _refresh_stats_async(), que
    sobe uma thread daemon e ninguém a espera. Num teste curto — que não faz
    request algum, por exemplo — o teardown chega com ela ainda no meio de
    _build_stats_data(), e ela segue rodando dentro do teste SEGUINTE,
    disputando o SQLAlchemy com ele: falhas intermitentes em testes que não
    têm nada a ver (IndexError dentro de .scalar() em _get_reclaimable_bytes).
    A thread solta o lock no finally, então adquiri-lo aqui = ela acabou.
    """
    if m._stats_refresh_lock.acquire(timeout=60):
        m._stats_refresh_lock.release()


def _reset_module_caches():
    """Zera caches/sinais de módulo que persistem entre testes (isolamento)."""
    m._reclaimable_cache.update({"total": 0, "ts": 0.0, "gen": -1})
    stats_panels.reset_all()
    m._stats_cache.update({"data": None, "ts": 0.0, "build_s": 0.0})
    m._historical_cache.update({"data": None, "ts": 0.0})
    m._activity_wake.clear()
    m._activity_loop_stop.clear()
    sysmetrics.reset()
    # Chaves por label/version id/user id — repetem entre testes (banco recriado)
    cloud_tree._base_cache.clear()
    cloud_media._timeline_cache.clear()
    cloud_media.indexer._scanned.clear()
    auth_mod._pin_fails.clear()
    auth_mod._auth_fails.clear()
    quota_mod.reset()
    cloud_replicas_mod.reset()
    smart_mod._last_errors.clear()


@pytest.fixture
def tmp_vol(tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    return vol


def _setup_app(tmp_vol, monkeypatch):
    """Cria engine/Session in-memory isolada e registra os overrides comuns
    (storage, get_db, SessionLocal). Retorna o sessionmaker para os testes
    poderem inserir dados de setup (ex: usuários) direto no banco."""
    engine = _make_engine(tmp_vol.parent / "test.db")
    db_mod.Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    # Desde a v8.0.0 main.py lê storage.X direto — não há mais alias local para
    # espelhar, então basta patchar o módulo storage.
    monkeypatch.setattr(storage_mod, "STORAGE_VOLUMES", [tmp_vol])
    monkeypatch.setattr(storage_mod, "STORAGE_DIR", tmp_vol)
    monkeypatch.setattr(storage_mod.shutil, "disk_usage", _fake_ample_disk_usage)
    monkeypatch.setattr(m.shutil, "disk_usage", _fake_ample_disk_usage)
    # Background tasks (_bg_*) abrem sua propria sessao via SessionLocal() em vez de
    # Depends(get_db) — aponta para o mesmo engine in-memory do teste, senao elas
    # operariam sobre o banco real (./backup.db) e pareceriam no-op nos testes.
    monkeypatch.setattr(m, "SessionLocal", Session)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    m.app.dependency_overrides[db_mod.get_db] = override_get_db
    return Session


def _create_user(Session, username, api_key, role="user"):
    db = Session()
    try:
        u = db_mod.User(username=username, api_key_hash=db_mod.hash_api_key(api_key),
                         role=role, is_active=True)
        db.add(u); db.commit(); db.refresh(u)
        return u.id
    finally:
        db.close()


@pytest.fixture
def client(tmp_vol, monkeypatch):
    """Client autenticado como admin por padrão (chave fixa 'testkey') — cobre a
    maioria dos testes, que exercitam a mecânica de backup e não o modelo de
    permissão em si. Admin não sofre restrição de posse, então o comportamento
    observado é equivalente ao antigo modo "sem autenticação"."""
    Session = _setup_app(tmp_vol, monkeypatch)
    _create_user(Session, "admin", ADMIN_KEY, role="admin")
    with TestClient(m.app) as c:
        c.headers.update({"X-API-Key": ADMIN_KEY})
        yield c
    m.app.dependency_overrides.clear()


@pytest.fixture
def auth_client(tmp_vol, monkeypatch):
    """Client SEM chave padrão nos headers — usado para testar o mecanismo de
    autenticação em si (sem chave / chave errada / chave correta). O banco já
    tem um usuário admin válido com a chave ADMIN_KEY."""
    Session = _setup_app(tmp_vol, monkeypatch)
    _create_user(Session, "admin", ADMIN_KEY, role="admin")
    with TestClient(m.app) as c:
        yield c
    m.app.dependency_overrides.clear()


@pytest.fixture
def two_users(tmp_vol, monkeypatch):
    """Três clients sobre o MESMO banco: admin, alice e bob — para testar que
    um usuário comum não enxerga/restaura/escreve backups de outro."""
    Session = _setup_app(tmp_vol, monkeypatch)
    _create_user(Session, "admin", ADMIN_KEY, role="admin")
    _create_user(Session, "alice", "alice-key", role="user")
    _create_user(Session, "bob", "bob-key", role="user")
    with TestClient(m.app) as admin_c:
        admin_c.headers.update({"X-API-Key": ADMIN_KEY})
        alice_c = TestClient(m.app)
        alice_c.headers.update({"X-API-Key": "alice-key"})
        bob_c = TestClient(m.app)
        bob_c.headers.update({"X-API-Key": "bob-key"})
        yield admin_c, alice_c, bob_c
    m.app.dependency_overrides.clear()


# -- Helpers para criar fixtures de backup/version via API --------------------

def make_backup(client, label="test-backup", client_name=None):
    body = {"label": label}
    if client_name:
        body["client_name"] = client_name
    r = client.post("/backups", json=body)
    assert r.status_code == 200
    return r.json()


def make_version(client, label="test-backup", version_key="2026-01-01T00:00:00"):
    r = client.post(f"/backups/{label}/versions", json={"version_key": version_key})
    assert r.status_code == 200
    return r.json()


def finish_version(client, label, version_key, status="done"):
    r = client.patch(f"/backups/{label}/versions/{version_key}", json={"status": status})
    assert r.status_code == 200
    return r.json()


def upload_file(client, label, version_key, path="/file.txt", content=b"hello", mtime=1000.0):
    import base64
    encoded_path = base64.b64encode(path.encode()).decode()
    r = client.post(
        "/upload",
        content=content,
        headers={
            "X-Backup-Label": label,
            "X-Version-Key": version_key,
            "X-Original-Path": encoded_path,
            "X-Mtime": str(mtime),
        },
    )
    assert r.status_code == 200
    return r.json()

"""
Models do banco de dados — v8.0.0
Suporte dual: SQLite (padrão) ou PostgreSQL (opcional via database.url).

SQLite:  configurado via database.path (padrão ./backup.db) — ideal para uso doméstico/NAS.
PostgreSQL: configurado via database.url (ex: postgresql://user:pass@host/db) —
            recomendado para ambientes com muitos uploads concorrentes.

Ambos vivem em config.json (ver server/config.py) e exigem reinício para valer,
já que a engine é criada no import deste módulo.
"""

from sqlalchemy import (
    create_engine, Column, Integer, BigInteger, String, Float, Boolean,
    DateTime, ForeignKey, UniqueConstraint, Index, event, text, Text, inspect,
    bindparam
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from sqlalchemy.pool import NullPool
from datetime import datetime
import os
import threading

import config

def _now():
    """Timestamp local naive — mesma convenção usada em todo o resto do servidor
    (main.py, nightly_cleanup.py, ...). Nome antigo (_utcnow) era enganoso: nunca
    usou UTC, sempre foi datetime.now() em hora local."""
    return datetime.now()

DATABASE_URL = config.get("database.url") or None
DB_PATH      = config.get("database.path")

if DATABASE_URL:
    # Valida que o driver PostgreSQL está instalado antes de tentar conectar
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        raise RuntimeError(
            "database.url está definida em config.json, mas o driver PostgreSQL não está instalado.\n"
            "  Instale com:  pip install -r requirements-postgres.txt\n"
            "  Raspberry Pi: sudo apt install -y python3-psycopg2"
        )
    # PostgreSQL: pool com health-check automático; sem pragmas SQLite.
    # O pool é dimensionado explicitamente: o default do SQLAlchemy (pool_size=5,
    # max_overflow=10) é um teto de 15 conexões, menor que o nº de requests que o
    # FastAPI processa em paralelo (endpoints síncronos rodam no threadpool do
    # anyio, 40 threads) somado às BackgroundTasks e aos jobs do scheduler — cada
    # um com sua própria Session. Passado o teto, o request 16 espera pool_timeout
    # e morre com "QueuePool limit of size 5 overflow 10 reached", que é como um
    # backup paralelo derrubava /register/batch com 500.
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_size=config.get("database.pool_size"),
        max_overflow=config.get("database.max_overflow"),
        pool_timeout=config.get("database.pool_timeout_seconds"),
        pool_recycle=1800,   # descarta conexões ociosas antes que o servidor as corte
    )
else:
    # SQLite: NullPool + WAL para melhor concorrência sem servidor externo
    engine = create_engine(
        f"sqlite:///{DB_PATH}",
        connect_args={"check_same_thread": False, "timeout": 60},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")           # leituras nao bloqueiam escritas
        cursor.execute("PRAGMA synchronous=NORMAL")          # mais rapido, ainda seguro
        cursor.execute("PRAGMA cache_size=-64000")           # 64MB de cache
        cursor.execute("PRAGMA temp_store=MEMORY")           # tabelas temp na RAM
        cursor.execute("PRAGMA mmap_size=268435456")         # 256MB mmap
        cursor.execute("PRAGMA foreign_keys=ON")             # enforça FKs declaradas nos modelos
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Serializa, dentro do processo, as operações longas no arquivo SQLite: o VACUUM
# da limpeza noturna (write lock por minutos) e o backup do banco (transação de
# leitura longa). Sem isso o backup das 01:00 batia no VACUUM ainda rodando e
# morria com "database is locked" ao gravar o próprio MaintenanceJob.
SQLITE_MAINTENANCE_LOCK = threading.Lock()

# Tamanho dos lotes para `col.in_(lista)`. O SQLite aceita no máximo 32766
# parâmetros por statement (SQLITE_MAX_VARIABLE_NUMBER; 999 antes da 3.32) e
# o SQLAlchemy gera um `?` por item: lista proporcional ao acervo precisa ir em
# lotes, ou dá "too many SQL variables". No PostgreSQL não há esse teto.
IN_CHUNK = 500


def chunked(seq, size: int | None = None):
    """Fatias consecutivas de `seq` com até `size` itens (padrão: IN_CHUNK, lido
    na chamada para que testes possam reduzi-lo)."""
    n = size or IN_CHUNK
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
Base = declarative_base()


# Status de BackupID/BackupVersion na lixeira.
TRASHED_STATUS = "trashed"

# Pasta do servidor (file server do /cloud): BackupID sem cliente, editável pelo
# navegador. Tem uma versão "live" (done, editada no lugar) e uma "trash" com o
# que foi excluído — status próprio para ficar fora de tudo que filtra "done".
SERVER_KIND         = "server"
SERVER_LIVE_KEY     = "live"
SERVER_TRASH_KEY    = "trash"
SERVER_TRASH_STATUS = "server-trash"


def live_label_filter():
    """BackupID fora da lixeira (status NULL em linhas antigas conta como vivo).
    Implementação única — era repetida em main, cloud_replicas e cloud_ui.tree."""
    from sqlalchemy import or_
    return or_(BackupID.status.is_(None), BackupID.status != TRASHED_STATUS)


def hash_api_key(raw: str) -> str:
    """SHA-256 hex — a chave em si nunca é persistida em texto puro."""
    import hashlib
    return hashlib.sha256(raw.encode()).hexdigest()


def hash_pin(pin: str) -> str:
    """PIN das fotos ocultas: scrypt com salt — PIN curto pede hash lento, não SHA-256."""
    import hashlib, secrets
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_pin(pin: str, stored: str) -> bool:
    import hashlib, hmac
    try:
        algo, salt_hex, h_hex = stored.split("$")
        salt = bytes.fromhex(salt_hex)
    except (ValueError, AttributeError):
        return False
    if algo != "scrypt":
        return False
    h = hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1)
    return hmac.compare_digest(h.hex(), h_hex)


class User(Base):
    __tablename__ = "users"

    id           = Column(Integer, primary_key=True)
    username     = Column(String, nullable=False, unique=True, index=True)
    api_key_hash = Column(String(64), nullable=False, unique=True, index=True)
    role         = Column(String, nullable=False, default="user")  # "admin" | "user"
    is_active    = Column(Boolean, nullable=False, default=True)
    created_at   = Column(DateTime, default=_now)
    # PIN numérico (hash, ver hash_pin) que destrava as fotos ocultas em /photos.
    # Definido pelo admin em Usuários; NULL = sem PIN, ocultas sem trava.
    hidden_pin_hash = Column(String, nullable=True)
    # Cota de armazenamento (v10.2.0): soma dos sha256 distintos dos labels do
    # usuário (ver quota.py). NULL = ilimitado. quota_alerted marca o aviso de 90%
    # já enviado, para não repetir a cada upload.
    quota_bytes   = Column(BigInteger, nullable=True)
    quota_alerted = Column(Boolean, nullable=False, default=False, server_default="0")
    # Bloqueio por PIN errado (ver auth.register_pin_attempt): persistido para
    # sobreviver a restart e valer entre workers — em memória, reiniciar zerava.
    pin_fails        = Column(Integer, nullable=False, default=0, server_default="0")
    pin_locked_until = Column(Float, nullable=True)


class RevokedSession(Base):
    """Cookies de sessão do /cloud encerrados por logout antes de vencer (ver
    auth.revoke_session). Só o hash do token; a limpeza noturna apaga os vencidos."""
    __tablename__ = "revoked_sessions"

    token_hash = Column(String(64), primary_key=True)
    exp        = Column(Integer, nullable=False, index=True)


class ApiKey(Base):
    """Chaves adicionais de um usuário, além da principal (users.api_key_hash).
    Escopo "client": autentica o mesmo usuário (mesmos backups), mas nunca com
    poderes de admin — é a chave que vai no CLI/PWA de um admin, para que a
    principal fique só no navegador. Ver auth.is_admin."""
    __tablename__ = "api_keys"

    id           = Column(Integer, primary_key=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name         = Column(String, nullable=False)
    key_hash     = Column(String(64), nullable=False, unique=True, index=True)
    scope        = Column(String, nullable=False, default="client")
    created_at   = Column(DateTime, default=_now)
    last_used_at = Column(DateTime, nullable=True)


class BackupID(Base):
    __tablename__ = "backup_ids"

    id            = Column(Integer, primary_key=True)
    label         = Column(String, nullable=False, unique=True, index=True)
    client_name   = Column(String, nullable=True, index=True)
    prefix        = Column(String, nullable=True)
    created_at    = Column(DateTime, default=_now)
    status        = Column(String, default="active")
    # Dono do backup — nullable durante a migração (ver bootstrap_admin_user /
    # backfill_backup_owners); usuário comum só enxerga/restaura labels onde
    # owner_user_id == User.id atual (ou é admin).
    owner_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    # Lixeira: label excluído por usuário comum (status == TRASHED_STATUS). Ver
    # main._trash_versions; a limpeza noturna apaga de vez após o prazo.
    trashed_at    = Column(DateTime, nullable=True)
    trashed_by    = Column(Integer, nullable=True)
    # Front cloud: o dono escolhe quais backups entram na galeria /photos (e são
    # indexados). Ligado por padrão — um backup de fotos não deveria precisar de opt-in.
    photos_enabled = Column(Boolean, nullable=False, default=True, server_default="1")
    # "backup" (escrito por um cliente, somente leitura no /cloud) ou SERVER_KIND.
    # Numa pasta do servidor, client_name guarda o nome exibido (o label é gerado).
    kind = Column(String, nullable=False, default="backup", server_default="backup")
    # Alerta de backup atrasado (v10.2.0, ver stale_alerts.py): sem versão done há
    # mais que este intervalo (+ tolerância) → aviso no Telegram. NULL = sem alerta.
    # stale_alerted_at marca o episódio já avisado (um alerta só até voltar).
    expected_interval_hours = Column(Integer, nullable=True)
    stale_alerted_at        = Column(DateTime, nullable=True)

    versions = relationship("BackupVersion", back_populates="backup",
                            order_by="BackupVersion.version_key.desc()", lazy="dynamic")
    owner    = relationship("User")


class BackupVersion(Base):
    __tablename__ = "backup_versions"
    __table_args__ = (
        UniqueConstraint("backup_label", "version_key", name="uq_label_version"),
        Index("idx_label_status_created", "backup_label", "status", "created_at"),
        Index("idx_version_created", "created_at"),
        Index("idx_version_finished", "finished_at"),
    )

    id             = Column(Integer, primary_key=True)
    backup_label   = Column(String, ForeignKey("backup_ids.label"), nullable=False)
    version_key    = Column(String, nullable=False)
    created_at     = Column(DateTime, default=_now)
    finished_at    = Column(DateTime, nullable=True)
    status         = Column(String, default="running")
    absorbed_count = Column(Integer, nullable=False, default=0, server_default="0")
    # Checkpoint de progresso para jobs rclone resumíveis: JSON com
    # {"done_dirs": [...]} dos diretórios já totalmente processados.
    progress_json  = Column(Text, nullable=True)
    # NULL = íntegra; "suspect" = referencia FileContent em quarentena.
    # Coluna própria, e não um valor novo em `status`: a limpeza noturna apaga
    # versões failed/incomplete, e todo o resto do código filtra status == "done".
    # Marcar a suspeita aqui não muda a visibilidade nem a retenção da versão.
    integrity_status = Column(String, nullable=True)
    # Lixeira: versão excluída por usuário comum fica com status TRASHED_STATUS
    # até o prazo vencer. Um status próprio, e não um flag, porque todo o código
    # que decide o que é "histórico vivo" já filtra status == "done" — e a
    # retenção/limpeza só apaga "failed"/"incomplete" explicitamente. O status
    # anterior é guardado para a restauração.
    trashed_at          = Column(DateTime, nullable=True)
    trashed_from_status = Column(String, nullable=True)
    trashed_by          = Column(Integer, nullable=True)
    # Resumo da versão (version_summary.py): cache do que as stats agregariam de
    # version_files. sum_status = status quando foi calculado; NULL = não resumida.
    sum_status        = Column(String, nullable=True)
    sum_file_count    = Column(Integer, nullable=True)
    sum_logical_bytes = Column(BigInteger, nullable=True)
    sum_added         = Column(Integer, nullable=True)
    sum_modified      = Column(Integer, nullable=True)
    sum_removed       = Column(Integer, nullable=True)
    sum_prev_id       = Column(Integer, nullable=True)

    backup = relationship("BackupID", back_populates="versions")
    files  = relationship("VersionFile", back_populates="version", lazy="dynamic",
                          cascade="all, delete-orphan")


class FileContent(Base):
    __tablename__ = "file_contents"

    sha256     = Column(String(64), primary_key=True)
    stored_at  = Column(String, nullable=False)
    size       = Column(BigInteger, nullable=False)
    encrypted  = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime, default=_now)
    # Quarentena: a validação de integridade provou que o arquivo sumiu de todos
    # os volumes confiáveis. A linha é PRESERVADA — apagá-la torna a perda
    # irreversível, porque toda reconciliação (rereplicate_*, backfill) parte
    # daqui e nada varre _content/ para reconstruir o índice.
    quarantined_at   = Column(DateTime, nullable=True)
    quarantine_reason = Column(Text, nullable=True)

    refs = relationship("VersionFile", back_populates="content", lazy="dynamic")


class FileContentCopy(Base):
    __tablename__ = "file_content_copies"
    __table_args__ = (
        UniqueConstraint("sha256", "volume_path", name="uq_sha256_volume"),
        Index("idx_fcc_volume", "volume_path"),
    )

    id          = Column(Integer, primary_key=True, autoincrement=True)
    sha256      = Column(String(64), ForeignKey("file_contents.sha256"), nullable=False)
    stored_at   = Column(String, nullable=False, unique=True)
    volume_path = Column(String, nullable=False)


class VersionFile(Base):
    __tablename__ = "version_files"
    __table_args__ = (
        UniqueConstraint("version_id", "original_path", name="uq_version_path"),
        # Composto (sha256, version_id): cobre tanto as buscas só por sha256 — sha256
        # é a coluna principal, então substitui o antigo idx_sha256 — quanto o EXISTS
        # de posse em _content_visible_to_user, que precisa do version_id logo em
        # seguida. Com as duas colunas no índice a sondagem não toca a heap.
        Index("idx_vf_sha_version", "sha256", "version_id"),
    )

    id            = Column(Integer, primary_key=True)
    version_id    = Column(Integer, ForeignKey("backup_versions.id"), nullable=False, index=True)
    original_path = Column(String, nullable=False)
    sha256        = Column(String(64), ForeignKey("file_contents.sha256"), nullable=False)
    mtime         = Column(Float, nullable=False)
    created_at    = Column(DateTime, default=_now)

    version = relationship("BackupVersion", back_populates="files")
    content = relationship("FileContent", back_populates="refs")


class ServerFolder(Base):
    """Pasta vazia de uma pasta do servidor. As demais pastas do drive são
    derivadas dos caminhos dos arquivos; esta tabela só existe para que "Nova
    pasta" apareça antes de receber arquivos."""
    __tablename__ = "server_folders"
    __table_args__ = (UniqueConstraint("label", "path", name="uq_server_folder"),)

    id    = Column(Integer, primary_key=True)
    label = Column(String, ForeignKey("backup_ids.label"), nullable=False, index=True)
    path  = Column(String, nullable=False)  # relativo à raiz da pasta, sem barras nas pontas


class ServerTrashEntry(Base):
    """Um item (arquivo ou pasta) excluído de uma pasta do servidor. Os
    VersionFile dele vão para a versão "trash" do label com o caminho prefixado
    por `token/` — o prefixo evita colisão quando o mesmo caminho é excluído de
    novo e diz quais linhas restaurar. A limpeza noturna apaga as entradas
    vencidas (storage.trash_retention_days)."""
    __tablename__ = "server_trash"

    id         = Column(Integer, primary_key=True)
    label      = Column(String, ForeignKey("backup_ids.label"), nullable=False, index=True)
    token      = Column(String, nullable=False, unique=True)
    path       = Column(String, nullable=False)  # caminho original do item
    is_dir     = Column(Boolean, nullable=False, default=False)
    deleted_at = Column(DateTime, default=_now, index=True)
    deleted_by = Column(Integer, nullable=True)


class MediaInfo(Base):
    """Metadados e miniaturas de foto/vídeo do front cloud — um registro por
    CONTEÚDO (sha256): com dedup, a mesma foto em 100 versões é processada uma vez.

    Sem FK para file_contents de propósito: com foreign_keys=ON ela travaria a
    limpeza de órfãos, que apaga FileContent sem saber desta tabela. O indexador
    (cloud_ui/media.py) varre e remove as linhas órfãs e suas miniaturas."""
    __tablename__ = "media_info"
    __table_args__ = (Index("idx_media_status", "status"),)

    sha256       = Column(String(64), primary_key=True)
    kind         = Column(String, nullable=False)                 # "image" | "video"
    status       = Column(String, nullable=False, default="done") # "done" | "failed"
    attempts     = Column(Integer, nullable=False, default=0)
    error        = Column(Text, nullable=True)
    width        = Column(Integer, nullable=True)                 # já com a rotação EXIF aplicada
    height       = Column(Integer, nullable=True)
    # Momento da captura (epoch, hora local) — EXIF DateTimeOriginal ou creation_time
    # do vídeo. NULL = sem data confiável; a timeline cai para o mtime do arquivo.
    taken_ts     = Column(Float, nullable=True)
    duration     = Column(Float, nullable=True)
    thumb_sm     = Column(String, nullable=True)
    thumb_lg     = Column(String, nullable=True)
    thumb_encrypted = Column(Boolean, nullable=False, default=False)
    # Revisão do formato das miniaturas (media.THUMB_REV): abaixo da atual, o
    # indexador refaz — é como miniaturas maiores chegam ao acervo já indexado.
    thumb_rev    = Column(Integer, nullable=False, default=0, server_default="0")
    processed_at = Column(DateTime, nullable=True)


class MaintenanceJob(Base):
    __tablename__ = "maintenance_jobs"

    id          = Column(Integer, primary_key=True)
    job_type    = Column(String, nullable=False)
    status      = Column(String, nullable=False, default="running")
    started_at  = Column(DateTime, default=_now)
    finished_at = Column(DateTime, nullable=True)
    summary     = Column(String, nullable=True)
    # Bytes efetivamente liberados pelo job (limpezas). Alimenta o total acumulado e
    # o gráfico "Espaço liberado por dia" da página de Estatísticas. Zero para jobs
    # que não liberam espaço (replicação, cifragem, backup do banco...).
    bytes_freed = Column(BigInteger, nullable=False, default=0, server_default="0")


class SsdCachePendingMove(Base):
    __tablename__ = "ssd_cache_pending_moves"

    sha256      = Column(String(64), ForeignKey("file_contents.sha256"), primary_key=True)
    ssd_path    = Column(String, nullable=False)
    dest_volume = Column(String, nullable=False)
    dest_path   = Column(String, nullable=False)
    created_at  = Column(DateTime, default=_now)
    retry_count = Column(Integer, nullable=False, default=0)


class RcloneBackupJob(Base):
    __tablename__ = "rclone_backup_jobs"

    id               = Column(Integer, primary_key=True)
    remote_name      = Column(String, nullable=False)
    remote_path      = Column(String, nullable=False, default="")
    display_name     = Column(String, nullable=False)
    target_label     = Column(String, nullable=False)
    cron_expr        = Column(String, nullable=True)
    enabled          = Column(Boolean, nullable=False, default=True)
    # Estratégia de listagem: "auto" (decide por backend), "walk" (incremental
    # dir a dir) ou "fast" (recursiva única) — força a escolha por job.
    strategy         = Column(String, nullable=False, default="auto", server_default="auto")
    # Pastas fora do backup, relativas a remote_path: JSON com a lista de caminhos
    # (ex.: uma pasta compartilhada que o iCloud recusa listar com HTTP 400).
    exclude_paths    = Column(Text, nullable=True)
    last_run_at      = Column(DateTime, nullable=True)
    last_run_status  = Column(String, nullable=True)
    last_run_message = Column(String, nullable=True)
    created_at       = Column(DateTime, default=_now)


class DiskSnapshot(Base):
    __tablename__ = "disk_snapshots"
    __table_args__ = (
        Index("ix_disk_snapshots_volume_sampled", "volume_path", "sampled_at"),
    )

    id          = Column(Integer, primary_key=True, autoincrement=True)
    volume_path = Column(String, nullable=False)
    used_pct    = Column(Float, nullable=False)
    sampled_at  = Column(DateTime, nullable=False, default=_now)


class DiskUsageDaily(Base):
    """Uma amostra por dia do uso total agregado de armazenamento (soma de todos os volumes),
    usada no gráfico de flutuação de disco ocupado da página de Estatísticas. Retenção de
    90 dias, podada pelo próprio job diário que grava a amostra (ver disk_history.py)."""
    __tablename__ = "disk_usage_daily"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    date        = Column(String, nullable=False, unique=True)  # "YYYY-MM-DD"
    used_bytes  = Column(BigInteger, nullable=False)
    total_bytes = Column(BigInteger, nullable=False)
    used_pct    = Column(Float, nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=_now)


class SmartSnapshot(Base):
    """Leitura SMART de um disco de storage (v10.2.0, ver smart.py). Uma linha por
    volume a cada smart.check_interval_hours; retenção de 90 dias. Contadores
    NULL = o disco não reporta aquele atributo (ex.: NVMe não tem realocados)."""
    __tablename__ = "smart_snapshots"
    __table_args__ = (
        Index("ix_smart_snapshots_volume_sampled", "volume_path", "sampled_at"),
    )

    id             = Column(Integer, primary_key=True, autoincrement=True)
    volume_path    = Column(String, nullable=False)
    device         = Column(String, nullable=False)
    sampled_at     = Column(DateTime, nullable=False, default=_now)
    passed         = Column(Boolean, nullable=True)
    temp_c         = Column(Integer, nullable=True)
    power_on_hours = Column(Integer, nullable=True)
    reallocated    = Column(Integer, nullable=True)
    pending        = Column(Integer, nullable=True)
    uncorrectable  = Column(Integer, nullable=True)
    model          = Column(String, nullable=True)


# Tipos de job cujo resumo pode citar bytes liberados. Restringir por tipo é
# essencial: o resumo de "ssd-cache-move" também traz "(N MB)", mas mover SSD →
# HDD não libera espaço algum.
_BYTES_FREED_JOB_TYPES = (
    "nightly-cleanup", "cleanup-by-date", "cleanup-orphans",
    "cleanup-versions", "auto-cleanup",
)

# Formatos escritos historicamente: "... liberado(s) (12.3 MB)" e "... 12.3 MB liberados".
# findall (e não search) porque a limpeza noturna cita dois valores no mesmo resumo:
# os órfãos e os temporários.
_RE_SUMMARY_MB = r'\(([\d.]+)\s*MB\)|([\d.]+)\s*MB liberados'


def _backfill_bytes_freed(conn, log) -> None:
    """Popula bytes_freed dos jobs antigos a partir do texto de summary.

    Chamado uma única vez, logo após a coluna ser criada. É aproximado por
    natureza (os resumos arredondam para 0,1 MB); jobs novos gravam o inteiro exato.
    """
    import re

    rows = conn.execute(text(
        "SELECT id, summary FROM maintenance_jobs "
        "WHERE status = 'done' AND summary IS NOT NULL AND job_type IN :types"
    ).bindparams(bindparam("types", expanding=True)), {"types": list(_BYTES_FREED_JOB_TYPES)}).fetchall()

    updates = []
    for job_id, summary in rows:
        mb = 0.0
        for paren, suffix in re.findall(_RE_SUMMARY_MB, summary):
            try:
                mb += float(paren or suffix)
            except ValueError:
                continue
        if mb > 0:
            updates.append({"id": job_id, "b": int(mb * 1024 * 1024)})

    if updates:
        conn.execute(text("UPDATE maintenance_jobs SET bytes_freed = :b WHERE id = :id"), updates)
        conn.commit()
    log.info(f"[db-migrate] bytes_freed retroalimentado em {len(updates)} job(s) de limpeza")


def init_db():
    import logging as _initlog
    _log_init = _initlog.getLogger("backup-server")

    Base.metadata.create_all(bind=engine)

    # Migração que precisa rodar em QUALQUER backend (create_all não adiciona
    # colunas a tabelas já existentes). Em bancos Postgres pré-existentes a
    # coluna progress_json não seria criada de outra forma.
    with engine.connect() as conn:
        try:
            if engine.dialect.name == "sqlite":
                conn.execute(text(
                    "ALTER TABLE backup_versions ADD COLUMN progress_json TEXT"
                ))
            else:
                conn.execute(text(
                    "ALTER TABLE backup_versions ADD COLUMN IF NOT EXISTS progress_json TEXT"
                ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna backup_versions.progress_json garantida")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idem para rclone_backup_jobs.strategy (escolha manual de estratégia).
    with engine.connect() as conn:
        try:
            if engine.dialect.name == "sqlite":
                conn.execute(text(
                    "ALTER TABLE rclone_backup_jobs ADD COLUMN strategy TEXT NOT NULL DEFAULT 'auto'"
                ))
            else:
                conn.execute(text(
                    "ALTER TABLE rclone_backup_jobs ADD COLUMN IF NOT EXISTS strategy TEXT NOT NULL DEFAULT 'auto'"
                ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna rclone_backup_jobs.strategy garantida")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idem para backup_ids.owner_user_id (backup por usuário).
    with engine.connect() as conn:
        try:
            if engine.dialect.name == "sqlite":
                conn.execute(text(
                    "ALTER TABLE backup_ids ADD COLUMN owner_user_id INTEGER"
                ))
            else:
                conn.execute(text(
                    "ALTER TABLE backup_ids ADD COLUMN IF NOT EXISTS owner_user_id INTEGER"
                ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna backup_ids.owner_user_id garantida")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idem para maintenance_jobs.bytes_freed (gráfico de espaço liberado por dia).
    # Só a criação da coluna dispara o backfill dos resumos antigos — por isso o
    # inspect antes do ALTER, e não um try/except: no Postgres o ADD COLUMN IF NOT
    # EXISTS não falha quando a coluna já existe, e o backfill rodaria a cada boot.
    with engine.connect() as conn:
        _mj_cols = {c["name"] for c in inspect(conn).get_columns("maintenance_jobs")}
        if "bytes_freed" not in _mj_cols:
            conn.execute(text(
                "ALTER TABLE maintenance_jobs ADD COLUMN bytes_freed BIGINT NOT NULL DEFAULT 0"
            ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna maintenance_jobs.bytes_freed adicionada")
            _backfill_bytes_freed(conn, _log_init)

    # Quarentena de integridade. Todas nullable e sem default, então o ALTER é
    # barato em tabela grande e bancos antigos já nascem com tudo NULL = íntegro.
    for _table, _col, _type in (
        ("file_contents",   "quarantined_at",    "TIMESTAMP"),
        ("file_contents",   "quarantine_reason", "TEXT"),
        ("backup_versions", "integrity_status",  "TEXT"),
        # Lixeira (exclusões de usuário comum).
        ("backup_versions", "trashed_at",          "TIMESTAMP"),
        ("backup_versions", "trashed_from_status", "TEXT"),
        ("backup_versions", "trashed_by",          "INTEGER"),
        ("backup_ids",      "trashed_at",          "TIMESTAMP"),
        ("backup_ids",      "trashed_by",          "INTEGER"),
        # Fotos: default constante, então o ALTER continua O(1) (SQLite e PG 11+).
        ("backup_ids",      "photos_enabled",      "BOOLEAN NOT NULL DEFAULT TRUE"),
        ("users",           "hidden_pin_hash",     "TEXT"),
        ("media_info",      "thumb_rev",           "INTEGER NOT NULL DEFAULT 0"),
        ("backup_ids",      "kind",                "TEXT NOT NULL DEFAULT 'backup'"),
        # v10.2.0: alerta de backup atrasado e cota por usuário.
        ("backup_ids",      "expected_interval_hours", "INTEGER"),
        ("backup_ids",      "stale_alerted_at",        "TIMESTAMP"),
        ("users",           "quota_bytes",             "BIGINT"),
        ("users",           "quota_alerted",           "BOOLEAN NOT NULL DEFAULT FALSE"),
        # v10.4.0: bloqueio do PIN das ocultas persistido.
        ("users",           "pin_fails",               "INTEGER NOT NULL DEFAULT 0"),
        ("users",           "pin_locked_until",        "FLOAT"),
        # v10.5.0: resumo por versão para as stats (version_summary.py).
        ("backup_versions", "sum_status",          "TEXT"),
        ("backup_versions", "sum_file_count",      "INTEGER"),
        ("backup_versions", "sum_logical_bytes",   "BIGINT"),
        ("backup_versions", "sum_added",           "INTEGER"),
        ("backup_versions", "sum_modified",        "INTEGER"),
        ("backup_versions", "sum_removed",         "INTEGER"),
        ("backup_versions", "sum_prev_id",         "INTEGER"),
        # v10.5.2: pastas excluídas por job rclone.
        ("rclone_backup_jobs", "exclude_paths",    "TEXT"),
    ):
        with engine.connect() as conn:
            try:
                if engine.dialect.name == "sqlite":
                    conn.execute(text(f"ALTER TABLE {_table} ADD COLUMN {_col} {_type}"))
                else:
                    conn.execute(text(
                        f"ALTER TABLE {_table} ADD COLUMN IF NOT EXISTS {_col} {_type}"
                    ))
                conn.commit()
                _log_init.info(f"[db-migrate] Coluna {_table}.{_col} garantida")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    raise

    # Demais migrações manuais apenas para SQLite — no PostgreSQL o schema é
    # criado via create_all (bancos novos) ou migração externa.
    if engine.dialect.name != "sqlite":
        _log_init.info(f"[db] Backend: {engine.dialect.name} — migrações SQLite ignoradas")
        return

    # O banco guarda hashes de chave e de PIN e todos os caminhos: só o dono lê
    # (config.json já nasce 0600; o SQLite nascia com o umask, em geral 0644).
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(f"{DB_PATH}{suffix}", 0o600)
        except OSError:
            pass

    _log_init.info("[db] Backend: SQLite — aplicando migrações incrementais")

    with engine.connect() as conn:
        # Migração: adiciona coluna encrypted em bancos existentes (ignora se já existir)
        try:
            conn.execute(text(
                "ALTER TABLE file_contents ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0"
            ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna file_contents.encrypted adicionada")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

        # Migração: adiciona absorbed_count em bancos existentes
        try:
            conn.execute(text(
                "ALTER TABLE backup_versions ADD COLUMN absorbed_count INTEGER NOT NULL DEFAULT 0"
            ))
            conn.commit()
            _log_init.info("[db-migrate] Coluna backup_versions.absorbed_count adicionada")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

        # (progress_json já é garantida acima para todos os backends)

        # Migração de índices: remove redundantes, cria composto otimizado
        _index_migrations = [
            # Remove índices de coluna única que o composto já cobre
            ("DROP INDEX IF EXISTS backup_versions_backup_label_index",
             "Removendo índice redundante: backup_versions.backup_label"),
            ("DROP INDEX IF EXISTS backup_versions_status_index",
             "Removendo índice redundante: backup_versions.status"),
            ("DROP INDEX IF EXISTS backup_versions_version_key_index",
             "Removendo índice redundante: backup_versions.version_key"),
            # Remove composto antigo (sem created_at) e cria o novo
            ("DROP INDEX IF EXISTS idx_label_status_key",
             "Removendo índice composto antigo: idx_label_status_key"),
            ("CREATE INDEX IF NOT EXISTS idx_label_status_created ON backup_versions (backup_label, status, created_at)",
             "Criando índice composto otimizado: idx_label_status_created"),
            # Remove índice redundante com a unique constraint (sha256, volume_path)
            ("DROP INDEX IF EXISTS idx_fcc_sha256",
             "Removendo índice redundante: file_content_copies.sha256"),
            # Remove índice redundante com a unique constraint (version_id, original_path)
            ("DROP INDEX IF EXISTS version_files_original_path_index",
             "Removendo índice redundante: version_files.original_path"),
            # Cria o composto (sha256, version_id) ANTES de dropar o idx_sha256 que
            # ele substitui — nessa ordem nenhuma busca por sha256 fica sem índice
            # no meio da migração, que num banco grande leva tempo.
            ("CREATE INDEX IF NOT EXISTS idx_vf_sha_version ON version_files (sha256, version_id)",
             "Criando índice composto otimizado: idx_vf_sha_version"),
            ("DROP INDEX IF EXISTS idx_sha256",
             "Removendo índice redundante: version_files.sha256 (coberto pelo composto)"),
        ]
        for stmt, msg in _index_migrations:
            conn.execute(text(stmt))
            _log_init.info(f"[db-migrate] {msg}")
        conn.commit()
        _log_init.info("[db-migrate] Migração de índices concluída")


def bootstrap_admin_user(api_key: str) -> None:
    """Primeira inicialização após a migração para backup por usuário: se
    nenhum User existir ainda, cria um admin cuja chave é o BACKUP_API_KEY
    atual — preserva o acesso de quem já usa essa chave, sem exigir troca
    imediata em nenhum cliente. Idempotente (não faz nada se já há usuários)."""
    if not api_key:
        return
    import logging
    log = logging.getLogger("backup-server")
    db = SessionLocal()
    try:
        if db.query(User).count() > 0:
            return
        admin = User(username="admin", api_key_hash=hash_api_key(api_key),
                     role="admin", is_active=True)
        db.add(admin)
        db.commit()
        db.refresh(admin)
        log.info(f"[db-migrate] Usuário admin '{admin.username}' criado a partir de BACKUP_API_KEY")
        _backfill_backup_owners(db, admin.id)
    finally:
        db.close()


def _backfill_backup_owners(db, owner_user_id: int) -> None:
    """Atribui owner_user_id a todo BackupID ainda sem dono (backups criados
    antes da migração por usuário) — garante que nenhum backup fique órfão."""
    import logging
    log = logging.getLogger("backup-server")
    n = (db.query(BackupID)
         .filter(BackupID.owner_user_id.is_(None))
         .update({"owner_user_id": owner_user_id}, synchronize_session=False))
    db.commit()
    if n:
        log.info(f"[db-migrate] {n} backup(s) existente(s) atribuído(s) ao usuário {owner_user_id}")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
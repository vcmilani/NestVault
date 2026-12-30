"""Backup automático do banco de dados (PostgreSQL ou SQLite) para os volumes de storage."""

import gzip
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import config
from cache_state import invalidate_activity
from database import DATABASE_URL, DB_PATH, SessionLocal, MaintenanceJob, engine, SQLITE_MAINTENANCE_LOCK
from sqlalchemy import text
from storage import healthy_volumes, note_io_error, fmt_bytes as _fmt_bytes

log = logging.getLogger("backup-server")

# Reatribuídos a quente por config.apply_runtime() — leia sempre o global.
DB_BACKUP_ENABLED   = config.get("db_backup.enabled")
DB_BACKUP_RETENTION = config.get("db_backup.retention")
DB_BACKUP_HOUR      = config.get("db_backup.hour")
DB_BACKUP_MINUTE    = config.get("db_backup.minute")

_BACKUP_SUBDIR = "_db_backups"
# Onde o backup é gerado antes de ir para os HDDs: o disco do SISTEMA, na pasta
# do próprio servidor — não ao lado do banco, que pode morar num HD
# (database.path=/mnt/hd-externo/backup.db). Também guarda o backup quando
# nenhum HDD está disponível.
SYSTEM_BACKUP_DIR = Path(__file__).resolve().parent / _BACKUP_SUBDIR
# Restos de uma execução interrompida (queda de energia, kill) mais velhos que
# isto são apagados no início da próxima. Ocultos: o glob da rotação não os vê.
_STALE_TMP_SECONDS = 3600

# Uma execução por vez (cron das 01:00 + botão da tela de manutenção). Duas no
# mesmo segundo compartilhariam o snapshot e o .tmp, e o os.replace podia
# publicar um .gz intercalado pelas duas.
_run_lock = threading.Lock()


def _backup_postgres(dest: Path) -> None:
    parsed = urlparse(DATABASE_URL)
    env = os.environ.copy()
    if parsed.password:
        env["PGPASSWORD"] = parsed.password
    cmd = [
        "pg_dump",
        f"--host={parsed.hostname or 'localhost'}",
        f"--port={parsed.port or 5432}",
        f"--username={parsed.username or 'postgres'}",
        f"--dbname={parsed.path.lstrip('/') or 'postgres'}",
        "--format=custom",
        f"--file={dest}",
    ]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"pg_dump falhou: {result.stderr.strip()}")


def _backup_sqlite(dest: Path) -> None:
    src  = sqlite3.connect(str(DB_PATH), timeout=60)  # mesmo busy_timeout do engine
    dst  = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        # A cópia herda o modo WAL do cabeçalho da origem; aberta depois (no
        # quick_check), criaria -wal/-shm ao lado do snapshot. Arquivo de backup
        # é autocontido: modo rollback. Restaurado, o servidor volta a pô-lo em
        # WAL no primeiro connect (PRAGMA journal_mode=WAL em database.py).
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()
        src.close()


def _unlink_snapshot(path: Path) -> None:
    for p in (path, *(path.with_name(path.name + sfx) for sfx in ("-wal", "-shm", "-journal"))):
        _unlink_quiet(p)


def _quick_check(path: Path) -> None:
    """PRAGMA quick_check no snapshot: pega truncamento e página corrompida sem o
    custo do integrity_check (que confere todos os índices) em bancos grandes."""
    # as_uri() escapa ?, # e % do caminho, que quebrariam um "file:{path}" cru.
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("PRAGMA quick_check").fetchall()
    finally:
        conn.close()
    result = "; ".join(str(r[0]) for r in rows[:5])
    if result != "ok":
        raise RuntimeError(f"snapshot do SQLite falhou no quick_check: {result}")


def _fsync_path(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass  # fsync de diretório não é suportado em todo FS; o rename já ocorreu


def _atomic_write(dest: Path, produce) -> int:
    """Gera dest via `produce(tmp)` num .tmp oculto ao lado dele + fsync + os.replace.

    Uma queda no meio deixa só o .tmp (que a rotação ignora e a próxima execução
    apaga), nunca um nestvault_db_* truncado contado como backup válido.
    Retorna o tamanho final em bytes."""
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        produce(tmp)
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _fsync_path(dest.parent)
    return dest.stat().st_size


def _write_gz_atomic(src: Path, dest: Path) -> int:
    """Comprime src em dest (gzip nível 6), atomicamente."""
    def produce(tmp: Path) -> None:
        with open(src, "rb") as fin, open(tmp, "wb") as raw:
            with gzip.GzipFile(filename=dest.name[:-3], mode="wb", fileobj=raw,
                               compresslevel=6) as gz:
                shutil.copyfileobj(fin, gz, 1024 * 1024)
    return _atomic_write(dest, produce)


def _copy_atomic(src: Path, dest: Path) -> int:
    """Copia o backup pronto do disco do sistema para um volume, atomicamente."""
    def produce(tmp: Path) -> None:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
    return _atomic_write(dest, produce)


def _local_backup_dir() -> Path:
    """_db_backups/ no disco do sistema (ver SYSTEM_BACKUP_DIR)."""
    return Path(SYSTEM_BACKUP_DIR).resolve()


def _unlink_quiet(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        log.warning(f"[db-backup] Não foi possível remover {path}: {e}")
        return False


def _cleanup_stale(backup_dir: Path) -> None:
    cutoff = time.time() - _STALE_TMP_SECONDS
    for pat in (".snapshot_*", ".nestvault_db_*.tmp"):
        for f in backup_dir.glob(pat):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    log.info(f"[db-backup] Resto de execução anterior removido: {f}")
            except OSError as e:
                log.warning(f"[db-backup] Não foi possível remover {f}: {e}")


def _rotate(backup_dir: Path, pattern: str, retention: int) -> int:
    files = sorted(backup_dir.glob(pattern))
    excess = files[: max(0, len(files) - retention)]
    for f in excess:
        try:
            f.unlink()
        except OSError as e:
            log.warning(f"[db-backup] Não foi possível remover backup antigo {f}: {e}")
    return len(excess)


def _estimate_db_size() -> int:
    """Retorna estimativa do tamanho do banco em bytes (0 se não for possível calcular)."""
    if DATABASE_URL:
        try:
            with engine.connect() as conn:
                return conn.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0
        except Exception as e:
            log.warning(f"[db-backup] Não foi possível estimar tamanho do banco PostgreSQL: {e}")
            return 0
    else:
        try:
            return Path(DB_PATH).stat().st_size
        except OSError:
            return 0


def run_db_backup() -> dict:
    """Exporta o banco de dados para todos os volumes saudáveis e aplica rotação de backups.

    A Session vive num try/finally: antes, o close() estava só nos dois caminhos de
    saída normais, então qualquer exceção no meio (_rotate, healthy_volumes, falha de
    commit) vazava a conexão para sempre — e este job roda diariamente, então cada
    falha encolhia permanentemente o pool do PostgreSQL.

    Concorrência: um disparo enquanto outro roda é ignorado (skipped=True, sem
    MaintenanceJob). No SQLite, espera o VACUUM da limpeza noturna terminar antes
    de gravar qualquer coisa no banco."""
    is_sqlite = not DATABASE_URL
    if not _run_lock.acquire(blocking=False):
        log.info("[db-backup] já em execução — ignorando disparo duplicado")
        return {"db_type": "sqlite" if is_sqlite else "postgresql",
                "files": [], "removed": 0, "skipped": True}
    try:
        if not is_sqlite:
            return _run_db_backup_session()
        if not SQLITE_MAINTENANCE_LOCK.acquire(blocking=False):
            log.info("[db-backup] aguardando VACUUM da limpeza noturna...")
            SQLITE_MAINTENANCE_LOCK.acquire()
            log.info("[db-backup] VACUUM concluído — iniciando backup")
        try:
            return _run_db_backup_session()
        finally:
            SQLITE_MAINTENANCE_LOCK.release()
    finally:
        _run_lock.release()


def _run_db_backup_session() -> dict:
    db = SessionLocal()
    try:
        return _run_db_backup(db)
    except Exception as e:
        # Sem isto o MaintenanceJob ficava "running" até o próximo reinício.
        log.exception("[db-backup] erro inesperado")
        try:
            db.rollback()
            for mj in db.query(MaintenanceJob).filter(
                MaintenanceJob.job_type == "db-backup", MaintenanceJob.status == "running"
            ).all():
                mj.status = "error"
                mj.finished_at = datetime.now()
                mj.summary = f"Erro: {e.__class__.__name__}: {e} — ver logs do servidor"
            db.commit()
        except Exception:
            log.exception("[db-backup] não foi possível marcar o job como erro")
        invalidate_activity()
        raise
    finally:
        db.close()


def _run_db_backup(db) -> dict:
    """Gera o backup UMA vez no disco do sistema e copia o arquivo pronto para os HDDs.

    1. staging: `_db_backups/` no disco do sistema (pasta do servidor), mesmo
       com o banco num HD. Sem espaço lá, o primeiro HDD que couber. No SSD do
       sistema o snapshot sai mais rápido — a transação de leitura dura menos, e o
       WAL cresce menos durante a cópia — e o gzip roda uma vez só.
    2. SQLite: snapshot → quick_check → .db.gz; PostgreSQL: pg_dump → .dump.
    3. cada HDD saudável recebe uma cópia atômica do arquivo pronto, e é rotacionado.
    4. no SSD o arquivo é apagado se algum HDD o recebeu (e, com ele, os backups
       que tinham ficado lá antes). Se nenhum HDD está disponível — LUKS travado
       depois de uma queda de energia —, o backup FICA no SSD, com rotação, e o
       job registra isso: protege contra corrupção do banco, não contra o SSD."""
    mj = MaintenanceJob(
        job_type="db-backup",
        status="running",
        summary="Iniciando backup do banco de dados...",
    )
    db.add(mj)
    db.commit()
    db.refresh(mj)
    mj_id = mj.id
    invalidate_activity()
    log.info(f"[db-backup] job #{mj_id} iniciado")

    def progress(msg: str) -> None:
        mj = db.get(MaintenanceJob, mj_id)
        if mj:
            mj.summary = msg
            db.commit()
        invalidate_activity()

    is_postgres = bool(DATABASE_URL)
    db_type     = "postgresql" if is_postgres else "sqlite"
    timestamp   = datetime.now().strftime("%Y%m%d_%H%M%S")
    if is_postgres:
        filename = f"nestvault_db_{timestamp}.dump"
        pattern  = "nestvault_db_*.dump"
    else:
        # .db.gz desde a v10.6.1; o glob cobre também os .db antigos, que saem
        # pela rotação normal conforme os novos entram (o nome ordena pela data).
        filename = f"nestvault_db_{timestamp}.db.gz"
        pattern  = "nestvault_db_*.db*"

    vol_dirs  = [v / _BACKUP_SUBDIR for v in healthy_volumes()]
    local_dir = _local_backup_dir()
    # Pasta do servidor dentro de um volume (instalação num HD): o arquivo lá é
    # um backup daquele volume como outro qualquer, não um staging a apagar.
    vol_resolved   = {d.resolve() for d in vol_dirs}
    local_is_volume = local_dir in vol_resolved
    db_size = _estimate_db_size()
    errors: list[str] = []
    saved: list[str] = []
    total_removed = 0
    raw_size = art_size = 0
    kept_local: Path | None = None

    def prepare(d: Path, need: int) -> bool:
        """mkdir + limpeza de restos + checagem de espaço; False = pular d."""
        try:
            d.mkdir(exist_ok=True)
        except OSError as e:
            note_io_error(e)
            log.warning(f"[db-backup] Não foi possível criar {d}: {e}")
            errors.append(f"{d.parent.name}: {e}")
            return False
        _cleanup_stale(d)
        if need <= 0:
            return True
        try:
            free = shutil.disk_usage(d).free
        except OSError as e:
            note_io_error(e)
            log.warning(f"[db-backup] Não foi possível verificar espaço em {d}: {e}")
            errors.append(f"{d.parent.name}: não foi possível verificar espaço — {e}")
            return False
        if free < need:
            msg = (f"espaço insuficiente em {d.parent.name}: {_fmt_bytes(free)} livres, "
                   f"estimativa {_fmt_bytes(need)}")
            log.warning(f"[db-backup] {msg}")
            errors.append(msg)
            return False
        return True

    # ── 1. staging ──────────────────────────────────────────────────────────
    # SQLite: snapshot cru + .gz convivem até o snapshot sair.
    stage_need = db_size if is_postgres else db_size * 2
    staging: Path | None = None
    candidates = [local_dir] + [d for d in vol_dirs if d.resolve() != local_dir]
    for d in candidates:
        if prepare(d, stage_need):
            staging = d
            break

    staged: Path | None = None
    if staging is not None:
        staged = staging / filename
        # ── 2. gera o arquivo, uma vez ──────────────────────────────────────
        if is_postgres:
            progress(f"Exportando (pg_dump) para {staged}...")
            try:
                art_size = _atomic_write(staged, _backup_postgres)
            except Exception as e:
                log.error(f"[db-backup] Falha ao gerar {staged}: {e}")
                errors.append(str(e))
                staged = None
        else:
            snap = staging / f".snapshot_{timestamp}.db"
            progress(f"Gerando snapshot do SQLite em {snap}...")
            try:
                _backup_sqlite(snap)
                raw_size = snap.stat().st_size
                _quick_check(snap)  # inválido: nenhum disco recebe o arquivo
                progress(f"Comprimindo para {staged}...")
                art_size = _write_gz_atomic(snap, staged)
            except Exception as e:
                log.error(f"[db-backup] Falha ao gerar o backup em {staging}: {e}")
                errors.append(str(e))
                staged = None
            finally:
                _unlink_snapshot(snap)

    if staged is not None:
        # ── 3. distribui para os HDDs ───────────────────────────────────────
        for d in vol_dirs:
            if d.resolve() == staging.resolve():
                saved.append(str(staged))
                log.info(f"[db-backup] Backup salvo: {staged}")
            else:
                if not prepare(d, art_size):
                    continue
                dest = d / filename
                progress(f"Copiando para {dest}...")
                try:
                    _copy_atomic(staged, dest)
                except Exception as e:
                    note_io_error(e)
                    log.error(f"[db-backup] Falha ao copiar para {dest}: {e}")
                    errors.append(f"{d.parent.name}: {e}")
                    continue
                saved.append(str(dest))
                log.info(f"[db-backup] Backup salvo: {dest}")
            removed = _rotate(d, pattern, DB_BACKUP_RETENTION)
            total_removed += removed
            if removed:
                log.info(f"[db-backup] {removed} backup(s) antigo(s) removido(s) de {d}")

        # ── 4. o que fica no disco do sistema ────────────────────────────────
        if staging == local_dir and not local_is_volume:
            if saved:
                # Movido: sai o de agora e os que tinham ficado no SSD com os
                # discos fora — os HDDs já têm um backup mais novo.
                for f in sorted(local_dir.glob(pattern)):
                    _unlink_quiet(f)
            else:
                kept_local = staged
                total_removed += _rotate(local_dir, pattern, DB_BACKUP_RETENTION)
                log.warning(f"[db-backup] Nenhum disco de backup disponível — "
                            f"backup mantido no disco do sistema: {staged}")

    size_note = (f"{_fmt_bytes(raw_size)} → {_fmt_bytes(art_size)} (gz)"
                 if not is_postgres and raw_size else None)
    if saved or kept_local:
        if saved:
            parts = [f"{len(saved)} volume(s) — tipo: {db_type}"]
        else:
            parts = [f"⚠ nenhum disco de backup disponível — mantido no disco do sistema "
                     f"({local_dir}) — tipo: {db_type}"]
        if size_note:
            parts.append(size_note)
        if total_removed:
            parts.append(f"{total_removed} backup(s) antigo(s) removido(s)")
        if errors:
            parts.append(f"{len(errors)} erro(s): {'; '.join(errors)}")
        status  = "done"
        summary = " — ".join(parts)
    else:
        status  = "error"
        summary = f"Nenhum backup criado — erros: {'; '.join(errors) or 'nenhum destino disponível'}"

    log.info(f"[db-backup] {summary}")
    mj = db.get(MaintenanceJob, mj_id)
    if mj:
        mj.status      = status
        mj.finished_at = datetime.now()
        mj.summary     = summary
        db.commit()
    invalidate_activity()

    result = {"db_type": db_type, "files": saved or ([str(kept_local)] if kept_local else []),
              "removed": total_removed, "kept_local": kept_local is not None}
    if status == "error":
        result["error"] = summary
    return result

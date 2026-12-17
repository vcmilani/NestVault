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
from storage import healthy_volumes, fmt_bytes as _fmt_bytes

log = logging.getLogger("backup-server")

# Reatribuídos a quente por config.apply_runtime() — leia sempre o global.
DB_BACKUP_ENABLED   = config.get("db_backup.enabled")
DB_BACKUP_RETENTION = config.get("db_backup.retention")
DB_BACKUP_HOUR      = config.get("db_backup.hour")
DB_BACKUP_MINUTE    = config.get("db_backup.minute")

_BACKUP_SUBDIR = "_db_backups"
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


def _write_gz_atomic(src: Path, dest: Path) -> int:
    """Comprime src em dest via arquivo .tmp oculto + fsync + os.replace.

    Uma queda no meio deixa só o .tmp (que a rotação ignora e a próxima execução
    apaga), nunca um nestvault_db_*.db.gz truncado contado como backup válido.
    Retorna o tamanho final em bytes."""
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as raw:
            with gzip.GzipFile(filename=dest.name[:-3], mode="wb", fileobj=raw,
                               compresslevel=6) as gz:
                shutil.copyfileobj(fin, gz, 1024 * 1024)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        dfd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass  # fsync de diretório não é suportado em todo FS; o rename já ocorreu
    return dest.stat().st_size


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

    volumes = healthy_volumes()
    if not volumes:
        summary = "Nenhum volume saudável disponível para backup do banco"
        log.error(f"[db-backup] {summary}")
        mj = db.get(MaintenanceJob, mj_id)
        if mj:
            mj.status = "error"
            mj.finished_at = datetime.now()
            mj.summary = summary
            db.commit()
        invalidate_activity()
        return {"db_type": db_type, "files": [], "removed": 0, "error": summary}

    db_size = _estimate_db_size()
    saved: list[str] = []
    total_removed = 0
    errors: list[str] = []
    # SQLite: um único snapshot validado por execução, comprimido para cada volume.
    snapshot: Path | None = None
    gz_size = 0
    aborted = False

    try:
        for vol in volumes:
            backup_dir = vol / _BACKUP_SUBDIR
            try:
                backup_dir.mkdir(exist_ok=True)
            except OSError as e:
                log.warning(f"[db-backup] Não foi possível criar {backup_dir}: {e}")
                errors.append(f"{vol.name}: {e}")
                continue
            _cleanup_stale(backup_dir)

            if db_size > 0:
                # O volume que recebe o snapshot guarda também o .gz ao lado dele.
                need = db_size * (2 if not is_postgres and snapshot is None else 1)
                try:
                    free = shutil.disk_usage(backup_dir).free
                except OSError as e:
                    log.warning(f"[db-backup] Não foi possível verificar espaço em {vol}: {e}")
                    errors.append(f"{vol.name}: não foi possível verificar espaço — {e}")
                    continue
                if free < need:
                    msg = f"espaço insuficiente em {vol.name}: {_fmt_bytes(free)} livres, estimativa {_fmt_bytes(need)}"
                    log.warning(f"[db-backup] {msg}")
                    errors.append(msg)
                    continue
                log.debug(f"[db-backup] {vol.name}: {_fmt_bytes(free)} livres, estimativa {_fmt_bytes(need)} — OK")

            dest = backup_dir / filename

            if not is_postgres and snapshot is None:
                snap = backup_dir / f".snapshot_{timestamp}.db"
                mj = db.get(MaintenanceJob, mj_id)
                if mj:
                    mj.summary = f"Gerando snapshot do SQLite em {snap}..."
                    db.commit()
                invalidate_activity()
                try:
                    _backup_sqlite(snap)
                except Exception as e:
                    # Falha de gravação neste volume: tenta o snapshot no próximo.
                    log.error(f"[db-backup] Falha ao gerar snapshot em {snap}: {e}")
                    errors.append(f"{vol.name}: {e}")
                    _unlink_snapshot(snap)
                    continue
                try:
                    _quick_check(snap)
                except Exception as e:
                    # Snapshot inválido: nenhum volume recebe o arquivo.
                    log.error(f"[db-backup] {e}")
                    errors.append(str(e))
                    _unlink_snapshot(snap)
                    aborted = True
                    break
                snapshot = snap

            mj = db.get(MaintenanceJob, mj_id)
            if mj:
                mj.summary = f"Exportando para {dest}..."
                db.commit()
            invalidate_activity()

            try:
                if is_postgres:
                    _backup_postgres(dest)
                else:
                    gz_size = _write_gz_atomic(snapshot, dest)
                saved.append(str(dest))
                log.info(f"[db-backup] Backup salvo: {dest}")
            except Exception as e:
                log.error(f"[db-backup] Falha ao gravar em {dest}: {e}")
                errors.append(f"{vol.name}: {e}")
                if dest.exists():
                    if _unlink_quiet(dest):
                        log.info(f"[db-backup] Arquivo parcial removido: {dest}")
                continue

            removed = _rotate(backup_dir, pattern, DB_BACKUP_RETENTION)
            total_removed += removed
            if removed:
                log.info(f"[db-backup] {removed} backup(s) antigo(s) removido(s) de {backup_dir}")
    finally:
        if snapshot is not None:
            _unlink_snapshot(snapshot)

    if saved and not aborted:
        parts = [f"{len(saved)} volume(s) — tipo: {db_type}"]
        if not is_postgres and db_size > 0:
            parts.append(f"{_fmt_bytes(db_size)} → {_fmt_bytes(gz_size)} (gz)")
        if total_removed:
            parts.append(f"{total_removed} backup(s) antigo(s) removido(s)")
        if errors:
            parts.append(f"{len(errors)} erro(s): {'; '.join(errors)}")
        status  = "done"
        summary = " — ".join(parts)
    else:
        status  = "error"
        summary = f"Nenhum backup criado — erros: {'; '.join(errors)}"

    log.info(f"[db-backup] {summary}")
    mj = db.get(MaintenanceJob, mj_id)
    if mj:
        mj.status      = status
        mj.finished_at = datetime.now()
        mj.summary     = summary
        db.commit()
    invalidate_activity()

    result = {"db_type": db_type, "files": saved, "removed": total_removed}
    if status == "error":
        result["error"] = summary
    return result

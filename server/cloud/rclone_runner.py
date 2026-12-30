"""Execução de jobs de cloud backup via rclone.

Diferença em relação ao runner.py padrão: não há tokens OAuth — o rclone
gerencia autenticação internamente via ~/.config/rclone/rclone.conf.

A estratégia é escolhida por backend (`run_rclone_backup_job` → `_uses_walk`),
mas pode ser forçada por job via `RcloneBackupJob.strategy`
("auto" | "walk" | "fast") — configurável na criação/edição do job em
/rclone-jobs, para os casos em que a heurística por backend não é ideal
(ex: pasta restrita causando timeout mesmo em backend "rápido").

CAMINHO RÁPIDO (`_run_fast_strategy`) — OneDrive, Google Drive, iCloud Drive e
qualquer backend com listagem recursiva eficiente:
  1. Uma única `rclone lsjson --recursive --fast-list` (varre tudo num só
     processo, com concorrência interna e reuso de conexão).
  2. Skip por mtime vs. última versão done (+ resume de versão incompleta).
  3. Download em lotes via `rclone copy --files-from` escopado à raiz.

WALK INCREMENTAL (`_run_walk_strategy`) — só para iCloud Photos
(iclouddrive/photos), que é lento/rate-limited e não completa listagem recursiva:
  1. Lista UM diretório por vez (`rclone lsjson` não recursivo), enfileirando
     subdiretórios — nunca uma listagem monolítica.
  2. Skip por mtime, ou por já estar registrado nesta versão (resume).
  3. Download por diretório: um único `rclone copy --max-depth 1 --files-from`
     com ingester concorrente (SHA-256 → dedup → store → encrypt → replicate →
     VersionFile), removendo cada arquivo do staging (disco limitado).
  4. Checkpoint em BackupVersion.progress_json: o resume continua na MESMA versão,
     pulando diretórios já concluídos sem re-listar.

Nota: o download usa `rclone copy` (escopado à raiz ou ao diretório) em vez de
`cat`/`copyto` por arquivo, porque a resolução de paths explícitos com nomes
unicode/acentuados falha em vários backends ('directory not found'); a listagem
usa as entradas reais devolvidas pelo servidor.
"""
import asyncio
import errno
import json
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import shutil

import config
import storage
import version_summary
from cache_state import invalidate_activity, mark_backup_activity
from sqlalchemy import func
from database import (
    BackupID, BackupVersion, FileContent, FileContentCopy, MaintenanceJob,
    RcloneBackupJob, SessionLocal, VersionFile, TRASHED_STATUS,
)

log = logging.getLogger("backup-server")

_PARALLEL_DOWNLOADS = 4   # --transfers do rclone

# Caminho rápido (OneDrive/GDrive/iCloud Drive): uma listagem recursiva única e
# download em lotes escopados à raiz.
_QUEUE_SIZE      = 6
_BATCH_MAX_FILES = 250
_BATCH_MAX_BYTES = 3 * 1024 ** 3   # 3 GB

# Walk incremental (iCloud Photos): o backend é lento e com rate-limit, então
# a LISTAGEM é feita um diretório por vez (rclone lsjson não recursivo), com
# checkpoint resumível. O DOWNLOAD reaproveita o mesmo mecanismo de lotes do
# caminho rápido (_download_batch/_bulk_copy) — agrupa até _BATCH_MAX_FILES
# arquivos de QUALQUER diretório num único rclone copy, em vez de 1 processo
# rclone por diretório pequeno.
_BATCH_IDLE_FLUSH   = 5.0    # segundos sem novo item na fila -> baixa o lote parcial
_CHECKPOINT_INTERVAL = 300.0  # segundos entre saves de checkpoint (era por contagem de itens)
# Teto da fila lister → batcher. Folga grande sobre _BATCH_MAX_FILES para o
# batcher nunca esperar o lister no meio de um lote, mas ainda limitado: sem
# teto, um remote com milhões de arquivos era enfileirado inteiro em memória.
_WALK_QUEUE_SIZE    = 2000

# Backends que exigem o walk incremental (não conseguem listagem recursiva
# eficiente). Critério atual: serviço de fotos do iCloud (iclouddrive/photos).
_WALK_SERVICES = {"photos"}
_MAX_RESUMES   = 3   # versão incompleta é abandonada após este número de resumes falhados


# Formatação de bytes: helper único do servidor (storage.fmt_bytes).
_fmt_size = storage.fmt_bytes


# Pastas do OneDrive que exigem autenticação adicional — ignoradas em todos os jobs.
# "Personal Vault" é o nome em inglês; "Cofre Pessoal" é o nome em PT-BR.
_ONEDRIVE_PROTECTED_FOLDERS = {"Personal Vault", "Cofre Pessoal"}
# Álbuns especiais do iCloud Photos que o rclone não consegue listar/baixar
# normalmente — ignorados apenas no walk incremental (list_dir_one_level).
_ICLOUD_PHOTOS_PROTECTED_FOLDERS = {"Recently Deleted"}
_IGNORED_SYSTEM_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}

# Erros em que a sessão do backend precisa ser renovada (iCloud): repetir em 10s
# não adianta — o backend só volta a responder depois de reautenticar. O 421
# ("Invalid global session") aparece quando os cookies do rclone.conf foram
# invalidados; o trust_token do iclouddrive expira a cada 30 dias e aí só
# `rclone config reconnect` resolve.
_SESSION_ERROR_MARKERS = (
    "invalid global session",
    "invalid session token",
    "x-apple-webauth-token",
    "421 misdirected request",
)
# Backoff (segundos) por tentativa quando o erro é de sessão, em vez dos 10s fixos.
_SESSION_RETRY_BACKOFF = (30, 90)


def _is_session_error(msg: str) -> bool:
    """True se a mensagem do rclone indica sessão inválida/expirada no backend."""
    low = msg.lower()
    return any(marker in low for marker in _SESSION_ERROR_MARKERS)


def _lsjson_failure(rc: int, err_msg: str, remote_name: str) -> str:
    """Mensagem de falha do lsjson, com a ação concreta quando é erro de sessão.

    O 421 sobrevive a qualquer retry: o trust_token do iclouddrive expira a cada
    30 dias e só reautenticação resolve. Sem a dica, last_run_message mostra só o
    JSON cru da Apple e não dá para saber o que fazer.
    """
    msg = f"rclone lsjson falhou ({rc}): {err_msg}"
    if _is_session_error(err_msg):
        msg += (
            f" — sessão do remote expirada; rode "
            f"`rclone config reconnect {remote_name}:` no servidor"
        )
    return msg


def _short_reason(err_msg: str) -> str:
    """Última linha útil do stderr do rclone, truncada para last_run_message."""
    lines = [ln.strip() for ln in err_msg.splitlines() if ln.strip()]
    reason = lines[-1] if lines else err_msg.strip()
    if len(reason) > _MAX_REASON_LEN:
        reason = reason[:_MAX_REASON_LEN] + "…"
    return reason


def _parse_lsjson(stdout: bytes) -> list[dict]:
    """Entradas do stdout do lsjson, inclusive de um run que falhou no meio.

    Quando algum diretório dá erro, o lsJSON do rclone retorna ANTES de escrever
    o "]" final (cmd/lsjson/lsjson.go): o stdout fica `[\\n{...},\\n{...}` sem
    fechar, e um json.loads do todo falha — antes isso virava [] e o job inteiro
    morria mesmo com quase tudo listado. Como cada item é um json.Marshal
    compacto numa linha própria (separados por ",\\n"), o fallback lê linha a
    linha e descarta só uma eventual linha cortada.
    """
    try:
        items = json.loads(stdout or b"[]")
        return items if isinstance(items, list) else []
    except (ValueError, TypeError):
        pass
    items = []
    for line in (stdout or b"").splitlines():
        line = line.strip().rstrip(b",")
        if not line.startswith(b"{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            items.append(item)
    return items


async def _sleep_before_retry(attempt: int, err_msg: str, what: str) -> None:
    """Espera antes de retentar, com backoff maior em erro de sessão."""
    if _is_session_error(err_msg):
        delay = _SESSION_RETRY_BACKOFF[
            min(attempt - 1, len(_SESSION_RETRY_BACKOFF) - 1)
        ]
        log.warning(
            f"[rclone] sessão do backend inválida em {what} — aguardando {delay}s "
            "para o rclone reautenticar"
        )
    else:
        delay = 10
    await asyncio.sleep(delay)



# ---------------------------------------------------------------------------
# Pastas excluídas por job
# ---------------------------------------------------------------------------

def job_excludes(raw: str | None) -> list[str]:
    """Lista de pastas excluídas gravada no job (JSON), normalizada."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    return normalize_excludes(items if isinstance(items, list) else [])


def normalize_excludes(paths) -> list[str]:
    """Sem barras nas pontas, sem vazios nem repetidos, na ordem dada."""
    out: list[str] = []
    for p in paths:
        p = str(p).strip().strip("/")
        if p and p not in out:
            out.append(p)
    return out


_GLOB_SPECIAL = re.compile(r"([*?\[\]{}\\])")


def _exclude_flags(excludes: list[str]) -> list[str]:
    """--exclude ancorado na raiz do job para cada pasta. A regra termina em /**,
    o que faz o rclone nem entrar na pasta (não só filtrar o resultado): é isso
    que evita o erro de listagem de uma pasta que o backend recusa."""
    flags: list[str] = []
    for p in excludes:
        flags += ["--exclude", "/" + _GLOB_SPECIAL.sub(r"\\\1", p) + "/**"]
    return flags


def _is_excluded(rel_path: str, excludes: list[str]) -> bool:
    return any(rel_path == p or rel_path.startswith(p + "/") for p in excludes)


@dataclass
class RcloneFileEntry:
    path: str    # relativo à raiz do remote_path configurado no job
    size: int
    mtime: float  # unix timestamp


# ---------------------------------------------------------------------------
# Serialização por remote
# ---------------------------------------------------------------------------

# Um run por remote de cada vez. A exclusão é por remote_name (não por job) e
# vive aqui, no runner, para cobrir os DOIS disparos: o agendado (scheduler
# chama run_rclone_backup_job direto) e o manual (POST /rclone/jobs/{id}/run).
#
# Por que: backends que guardam sessão no rclone.conf — o iclouddrive regrava
# cookies e trust_token nele — são invalidados quando dois processos rclone
# reautenticam em paralelo e um sobrescreve os cookies do outro, o que aparece
# como "HTTP error 421 (Invalid global session)". Dois jobs distintos apontando
# para pastas diferentes do mesmo remote bastam para provocar isso.
#
# Um set em vez de asyncio.Lock: só precisamos de try-lock (quem chega depois é
# descartado, não enfileirado), o asyncio é single-thread — não há await entre
# o teste e a inserção — e o set não fica preso ao event loop em que foi criado.
_busy_remotes: set[str] = set()
# Jobs de fato em execução neste processo — o que o cancelamento precisa saber.
# Não dá para derivar de _busy_remotes: outro job no mesmo remote o ocupa.
_running_jobs: set[int] = set()


def is_remote_busy(remote_name: str) -> bool:
    """True se já há um job rodando neste remote (agendado ou manual)."""
    return remote_name in _busy_remotes


def is_job_running(job_id: int) -> bool:
    """True se este job está executando agora neste processo."""
    return job_id in _running_jobs


@contextmanager
def _remote_slot(remote_name: str, job_id: int):
    _busy_remotes.add(remote_name)
    _running_jobs.add(job_id)
    try:
        yield
    finally:
        _busy_remotes.discard(remote_name)
        _running_jobs.discard(job_id)


# ---------------------------------------------------------------------------
# Helpers de subprocess rclone
# ---------------------------------------------------------------------------

def _rclone_env() -> dict:
    """Env do subprocess rclone, com RCLONE_CONFIG quando configurado.

    O binário resolve RCLONE_CONFIG por conta própria a partir do env herdado;
    passamos explicitamente para que o valor venha do config.json e não do
    ambiente em que o uvicorn por acaso subiu.
    """
    env = os.environ.copy()
    cfg = config.get("rclone.config_path")
    if cfg:
        env["RCLONE_CONFIG"] = cfg
    return env

async def _rclone_run(*args: str, timeout: int = 300) -> tuple[bytes, bytes, int]:
    """Executa rclone com os args dados. Nunca usa shell=True."""
    proc = await asyncio.create_subprocess_exec(
        "rclone", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"rclone {args[0]} excedeu timeout de {timeout}s")
    return stdout, stderr, proc.returncode


async def _run_lsjson(*args: str, timeout: int = 14400) -> tuple[bytes, bytes, int]:
    """Executa rclone lsjson com teto total generoso (default 4h).

    lsjson com --fast-list bufferiza toda a saída e só escreve no stdout ao
    final da varredura, então detectar travamento por ausência de dados no
    stdout gera falso-positivo em remotes grandes (iCloud Photos pode levar
    >10min só para listar). Em vez disso, usamos um teto total amplo e
    delegamos a detecção de conexão morta ao próprio rclone via
    --timeout/--contimeout (passados pelo chamador), que aborta IO travado
    em ~5min sem precisar de heurística nossa.
    """
    proc = await asyncio.create_subprocess_exec(
        "rclone", "lsjson", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"rclone lsjson excedeu timeout total de {timeout}s")
    return stdout, stderr, proc.returncode


async def list_remotes() -> list[str]:
    """Lista remotes configurados no rclone config do sistema."""
    stdout, _, rc = await _rclone_run("listremotes")
    if rc != 0:
        return []
    return [r.rstrip(":") for r in stdout.decode().splitlines() if r.strip()]


def _unique_version_key(db, label: str) -> str:
    """Chave da versão nova: o timestamp, com sufixo -2, -3… se já existir. Dois
    runs no mesmo segundo (job manual + agendado) batiam na unique
    (label, version_key) e o segundo caía com IntegrityError."""
    base = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S")
    key, n = base, 1
    while db.query(BackupVersion.id).filter(BackupVersion.backup_label == label,
                                            BackupVersion.version_key == key).first():
        n += 1
        key = f"{base}-{n}"
    return key


async def _remote_config(remote_name: str) -> dict:
    """Retorna a config do remote (type, service, ...) via `rclone config dump`.

    Em falha de detecção retorna {} — o chamador trata como caminho rápido.
    """
    stdout, _, rc = await _rclone_run("config", "dump", timeout=30)
    if rc != 0:
        return {}
    try:
        return json.loads(stdout or b"{}").get(remote_name, {}) or {}
    except Exception:
        return {}


def _uses_walk(cfg: dict) -> bool:
    """Decide a estratégia: walk incremental só para backends lentos (fotos do
    iCloud). Qualquer outro backend usa o caminho rápido (listagem recursiva)."""
    return cfg.get("service") in _WALK_SERVICES


async def browse_remote(remote_name: str, remote_path: str = "") -> list[dict]:
    """Lista subpastas (não recursivo) em remote_name:remote_path."""
    src = f"{remote_name}:{remote_path}" if remote_path else f"{remote_name}:"
    stdout, stderr, rc = await _rclone_run("lsjson", "--dirs-only", src, timeout=60)
    if rc != 0:
        raise RuntimeError(f"rclone lsjson falhou ({rc}): {stderr.decode().strip()}")
    items = json.loads(stdout or b"[]")
    return [
        {"name": item["Name"], "path": item["Path"]}
        for item in items
        if item["Name"] not in _ONEDRIVE_PROTECTED_FOLDERS
    ]


async def list_dir_one_level(
    remote_name: str, remote_path: str, rel_dir: str, *, retries: int = 3,
    timeout: int = 1800,
) -> tuple[list[RcloneFileEntry], list[str]]:
    """Lista UM nível de remote_name:{remote_path}/{rel_dir} (não recursivo).

    Retorna (arquivos, subdiretórios), ambos com paths relativos à raiz do job
    (remote_path) — consistente com RcloneFileEntry.path e VersionFile.original_path.

    Base do walk incremental: cada chamada lista só um diretório, então o backend
    (ex: iCloud Photos) nunca precisa entregar a biblioteca inteira de uma vez.
    """
    full = "/".join(p for p in (remote_path, rel_dir) if p)
    src = f"{remote_name}:{full}" if full else f"{remote_name}:"

    stdout = b"[]"
    for attempt in range(1, retries + 1):
        stdout, stderr, rc = await _run_lsjson(
            "--drive-skip-dangling-shortcuts",
            "--timeout", "300s",
            "--contimeout", "60s",
            src,
            timeout=timeout,
        )
        if rc == 0:
            break
        err_msg = stderr.decode().strip()
        if attempt < retries:
            log.warning(
                f"[rclone] lsjson de {rel_dir or '/'} falhou "
                f"(tentativa {attempt}/{retries}): {err_msg} — retentando"
            )
            await _sleep_before_retry(attempt, err_msg, f"lsjson de {rel_dir or '/'}")
        else:
            raise RuntimeError(_lsjson_failure(rc, err_msg, remote_name))

    files: list[RcloneFileEntry] = []
    subdirs: list[str] = []
    for item in json.loads(stdout or b"[]"):
        name = item["Name"]
        rel = f"{rel_dir}/{name}" if rel_dir else name
        if item.get("IsDir"):
            if name in _ONEDRIVE_PROTECTED_FOLDERS or name in _ICLOUD_PHOTOS_PROTECTED_FOLDERS:
                log.info(f"[rclone] pasta protegida ignorada: {name!r}")
                continue
            subdirs.append(rel)
            continue
        if name in _IGNORED_SYSTEM_FILES:
            continue
        try:
            mtime = datetime.fromisoformat(
                item["ModTime"].replace("Z", "+00:00")
            ).timestamp()
        except Exception:
            mtime = 0.0
        files.append(RcloneFileEntry(path=rel, size=item.get("Size", 0), mtime=mtime))
    return files, subdirs


async def list_files_recursive(
    remote_name: str, remote_path: str, *, retries: int = 3,
    errors: list[str] | None = None, excludes: list[str] | None = None,
) -> list[RcloneFileEntry]:
    """Lista todos os arquivos recursivamente (caminho rápido — uma chamada).

    Eficiente em backends que suportam listagem recursiva (OneDrive, GDrive,
    iCloud Drive): o rclone varre tudo num só processo, com concorrência interna
    e reuso de conexão. NÃO usar para iCloud Photos (usa o walk incremental).

    Falha parcial não perde a listagem: quando o rclone aborta em alguns
    diretórios (ex: 421 do iCloud no meio da varredura) ele ainda entrega no
    stdout tudo que listou, e é isso que o backup usa — antes o job inteiro
    morria por causa de um punhado de pastas. O motivo vai para `errors`, o que
    faz a versão terminar como "incomplete" em vez de "done": ela não pode virar
    baseline de skip-por-mtime nem de retenção com arquivos faltando.
    """
    src = f"{remote_name}:{remote_path}" if remote_path else f"{remote_name}:"
    rc = 0
    best: list[dict] = []
    best_err = ""
    for attempt in range(1, retries + 1):
        exclude_flags: list[str] = []
        for folder in _ONEDRIVE_PROTECTED_FOLDERS:
            exclude_flags += ["--exclude", f"{folder}/**"]
        exclude_flags += _exclude_flags(excludes or [])
        stdout, stderr, rc = await _run_lsjson(
            "--recursive", "--fast-list",
            "--drive-skip-dangling-shortcuts",
            "--timeout", "300s",
            "--contimeout", "60s",
            *exclude_flags,
            "--exclude", ".DS_Store",
            "--exclude", "Thumbs.db",
            "--exclude", "desktop.ini",
            src,
        )
        items = _parse_lsjson(stdout)
        if rc == 0:
            best, best_err = items, ""
            break
        err_msg = stderr.decode().strip()
        # Guarda a tentativa mais completa: com a sessão morrendo, a retry pode
        # voltar com menos entradas (ou nenhuma) do que a primeira.
        if items and len(items) > len(best):
            best = items
        best_err = best_err or err_msg
        if attempt < retries:
            log.warning(
                f"[rclone] lsjson falhou (tentativa {attempt}/{retries}): {err_msg} "
                f"— retentando"
            )
            await _sleep_before_retry(attempt, err_msg, "lsjson recursivo")
        elif not best:
            raise RuntimeError(_lsjson_failure(rc, err_msg, remote_name))

    if best_err:
        reason = _short_reason(best_err)
        log.warning(
            f"[rclone] listagem de {src} incompleta ({len(best)} entrada(s) "
            f"aproveitada(s)): {reason}"
        )
        if errors is not None:
            errors.append(f"listagem incompleta: {reason}")

    result = []
    filtered_protected: set[str] = set()
    for item in best:
        if item.get("IsDir"):
            continue
        if Path(item["Path"]).name in _IGNORED_SYSTEM_FILES:
            continue
        if excludes and _is_excluded(item["Path"], excludes):
            continue  # defensivo: o --exclude já impede o rclone de listar
        top_folder = item["Path"].split("/")[0]
        if top_folder in _ONEDRIVE_PROTECTED_FOLDERS:
            filtered_protected.add(top_folder)
            continue
        try:
            mtime = datetime.fromisoformat(
                item["ModTime"].replace("Z", "+00:00")
            ).timestamp()
        except Exception:
            mtime = 0.0
        result.append(RcloneFileEntry(
            path=item["Path"],
            size=item.get("Size", 0),
            mtime=mtime,
        ))
    for name in filtered_protected:
        log.info(f"[rclone] pasta protegida ignorada: {name!r}")
    return result


def _hash_file(path: Path) -> tuple[str, int]:
    """Calcula SHA-256 e tamanho de um arquivo local (bloqueante)."""
    return storage.file_sha256(path), path.stat().st_size


# ---------------------------------------------------------------------------
# Dedup, store, encrypt, replicate
# ---------------------------------------------------------------------------

def _register_version_file(db, version_id: int, entry, sha256: str) -> None:
    """Registra o VersionFile (idempotente — seguro em re-processamento/resume)."""
    existing = (
        db.query(VersionFile)
        .filter(
            VersionFile.version_id == version_id,
            VersionFile.original_path == entry.path,
        )
        .first()
    )
    if existing is not None:
        return
    db.add(VersionFile(
        version_id=version_id,
        original_path=entry.path,
        sha256=sha256,
        mtime=entry.mtime,
    ))
    db.commit()


def _register_version_file_sync(version_id: int, entry, sha256: str) -> None:
    """Versão para asyncio.to_thread: abre a própria Session em vez de
    compartilhar a do event loop entre threads (Session não é thread-safe;
    commits concorrentes expirariam objetos ORM em uso por outra coroutine)."""
    db = SessionLocal()
    try:
        _register_version_file(db, version_id, entry, sha256)
    finally:
        db.close()


def _pick_write_target() -> tuple["Path | None", "Path | None"]:
    """(hdd, ssd) do próximo lote. Bloqueante (statvfs + query) — via to_thread.

    Mesmo critério do /upload: grava no SSD cache quando ele está habilitado e
    dentro do teto, e o worker de move leva ao HDD depois. Sem nenhum HDD
    disponível (discos LUKS travados depois de uma queda de energia), o teto
    ssd_cache.max_gb é ignorado e o SSD segura os backups até o piso de espaço
    livre — os moves rodam quando os discos voltarem.

    hdd=None significa "nenhum disco de backup disponível"."""
    hdd = storage.pick_volume() if storage.writable_volumes() else None
    db = SessionLocal()
    try:
        ssd = storage.ssd_cache_write_dir(db, over_budget=hdd is None)
    finally:
        db.close()
    if hdd is None and ssd is None:
        raise RuntimeError(
            "Discos de backup indisponíveis e SSD cache sem espaço (ou desabilitado) "
            "— o backup será retomado quando os discos voltarem"
        )
    return hdd, ssd


def _process_file_sync(
    version_id: int,
    entry,
    tmp_path: Path,
    sha256: str,
    size: int,
    volume: "Path | None",
    enc_key: bytes | None,
    ssd: "Path | None" = None,
) -> None:
    """Dedup, store, encrypt, replicate e registro no banco de um arquivo baixado.
    Bloqueante (I/O + criptografia) — roda via asyncio.to_thread com Session
    própria (ver _register_version_file_sync).

    Mesmo caminho do /upload: a dedup exige uma cópia legível (e repara a partir
    do arquivo baixado quando não há nenhuma — antes o VersionFile era registrado
    apontando para um conteúdo que podia já não existir em disco), o conteúdo
    novo só é registrado depois de conferido (decifrar + re-hashear), e um
    registro concorrente do mesmo sha256 não derruba o arquivo.

    volume é o HDD de destino (None com todos os discos fora do ar); ssd, quando
    dado, é onde o conteúdo novo é gravado — com pendência de move para o HDD."""
    # Job rclone também é atividade de backup: mantém o gate de ociosidade do SSD
    # cache ciente do tráfego de disco que ele gera (ver _should_process_ssd_moves).
    mark_backup_activity()
    db = SessionLocal()
    try:
        fc = db.get(FileContent, sha256)
        replica_source = None
        if fc is not None:
            # Um reparo grava no próprio local do lote: o SSD só serve se ele
            # for o único lugar disponível (reparo no SSD sem pendência viraria
            # órfão para a reconciliação recriar depois).
            replica_source = storage.dedup_or_repair(
                db, fc, tmp_path, volume if volume is not None else ssd,
                what=f"rclone {entry.path!r}", trust_degraded=volume is None,
            )
            db.commit()
        else:
            replica_source = _store_new_content_sync(
                db, sha256, size, tmp_path, volume, enc_key, ssd=ssd,
            )
        if replica_source is not None:
            storage.ensure_replicas(sha256, replica_source, db)
            db.commit()

        _register_version_file(db, version_id, entry, sha256)
    finally:
        db.close()


def _store_new_content_sync(db, sha256: str, size: int, tmp_path: Path,
                            volume: "Path | None", enc_key: bytes | None,
                            ssd: "Path | None" = None) -> Path | None:
    """Grava e registra conteúdo novo. Retorna o path para réplicas, ou None se
    um registro concorrente do mesmo sha256 (outro job, um /upload) venceu ou
    se o conteúdo foi para o SSD cache (as réplicas saem do move para o HDD)."""
    from sqlalchemy.exc import IntegrityError

    dest = storage.ssd_content_path(sha256) if ssd is not None else storage.content_path(sha256, volume)
    storage.stage_content(tmp_path, dest, sha256, bool(enc_key), enc_key)
    try:
        db.add(FileContent(sha256=sha256, stored_at=str(dest), size=size, encrypted=bool(enc_key)))
        db.flush()
        if ssd is not None:
            storage.register_ssd_cached_content(db, sha256, dest, volume)
        else:
            storage.insert_copy_row(db, sha256, str(dest), str(volume))
        db.commit()
    except IntegrityError:
        db.rollback()
        # O arquivo em dest só fica se for a cópia que o vencedor registrou —
        # mesmo critério de main._store_new_content. Caso contrário ele não tem
        # linha nenhuma e seria lixo permanente.
        registered = db.query(FileContentCopy).filter(
            FileContentCopy.stored_at == str(dest)).first() is not None
        if not registered:
            dest.unlink(missing_ok=True)
        log.info(f"[rclone] {sha256[:8]}… registrado em paralelo por outro processo — usando o existente")
        return None
    return None if ssd is not None else dest


# ---------------------------------------------------------------------------
# Checkpoint do walk
# ---------------------------------------------------------------------------

def _load_checkpoint(version) -> tuple[set[str], list[str], int]:
    """Lê (done_dirs, pending_dirs, resume_count) do progress_json da versão."""
    if not version.progress_json:
        return set(), [], 0
    try:
        data = json.loads(version.progress_json)
        return (
            set(data.get("done_dirs", [])),
            list(data.get("pending_dirs", [])),
            int(data.get("resume_count", 0)),
        )
    except Exception:
        return set(), [], 0


def _save_checkpoint_sync(
    version_id: int, done_dirs: set[str], pending_dirs: list[str], resume_count: int
) -> None:
    """Persiste o checkpoint do walk no progress_json da versão.
    Abre a própria Session (roda via asyncio.to_thread — ver
    _register_version_file_sync) e recebe o id como valor plano."""
    db = SessionLocal()
    try:
        version = db.get(BackupVersion, version_id)
        if version is None:
            return
        version.progress_json = json.dumps({
            # Ordem não importa — _load_checkpoint carrega como set(). sorted()
            # custava caro repetido a cada save numa biblioteca com milhares de
            # diretórios (done_dirs cresce ao longo do run).
            "done_dirs": list(done_dirs),
            "pending_dirs": pending_dirs,
            "resume_count": resume_count,
        })
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Caminho rápido: download em lote escopado à raiz (producer/consumer)
# ---------------------------------------------------------------------------

async def _bulk_copy(
    remote_name: str, remote_path: str, files_from: Path, staging: Path,
    *, ignore_size: bool = False,
) -> tuple[int, str]:
    """Baixa em lote via `rclone copy --files-from` a partir da raiz do job.

    Por que a raiz do job e não o diretório pai de cada arquivo: o rclone
    resolve um path explícito (ex: remote:Love/Maitê) caminhando e comparando
    nomes componente a componente, o que falha em nomes unicode/acentuados
    ('directory not found'). A listagem recursiva a partir da raiz configurada
    do job usa as entradas devolvidas pelo servidor — o mesmo mecanismo de
    list_files_recursive que funciona — então os caminhos relativos do
    --files-from casam corretamente.

    ignore_size desliga a verificação de tamanho pós-transferência. Só é usado
    no retry de _download_batch, para packages do iCloud — ver a nota lá.
    """
    src = f"{remote_name}:{remote_path}" if remote_path else f"{remote_name}:"
    proc = await asyncio.create_subprocess_exec(
        "rclone", "copy", src, str(staging),
        "--files-from", str(files_from),
        "--fast-list",
        "--drive-skip-dangling-shortcuts",
        "--transfers", str(_PARALLEL_DOWNLOADS),
        "--checkers", "8",
        "--retries", "3",
        "--timeout", "300s",
        "--contimeout", "60s",
        *(["--ignore-size"] if ignore_size else []),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    stderr_bytes = await proc.stderr.read()
    await proc.wait()
    return proc.returncode, stderr_bytes.decode(errors="replace").strip()


# Linhas de erro por arquivo no stderr do rclone:
#   2026/09/09 00:26:13 ERROR : <path>: <motivo>
_RCLONE_ERROR_RE = re.compile(
    r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} ERROR : (?P<path>.+?): (?P<reason>.+)$"
)
# Sufixo do arquivo temporário do rclone durante a transferência:
#   Playgrounds/Gráfico.playgroundbook.f49f2d34.partial
_RCLONE_PARTIAL_RE = re.compile(r"(?:\.[0-9a-f]{4,16})?\.partial$")
_MAX_REASON_LEN = 200

# Falhas que nenhum retry resolve: arquivo sem permissão, atalho quebrado/órfão,
# item que o backend se recusa a exportar. Tratá-las como erro comum prendia a
# versão em "incomplete" para sempre — o próximo run re-tentava os mesmos
# arquivos, falhava igual, e nunca fechava um baseline "done". Elas saem da
# versão e são reportadas à parte (ver `unavailable` em _download_batch).
#
# A mensagem genérica entra aqui de propósito: o --drive-skip-dangling-shortcuts
# e os arquivos sem permissão do Drive são pulados SEM linha ERROR no stderr, e é
# exatamente esse caso que sobra sem staged e sem motivo.
_PERMANENT_ERROR_MARKERS = (
    "não baixado pelo rclone",
    "permission denied",
    "insufficientfilepermissions",
    "cannotdownloadabusivefile",
    "cannotdownloadfile",
    "filenotdownloadable",
    "notdownloadable",
    "error 403",
    "error 404",
    "forbidden",
    "access denied",
    "object not found",
    "no such file or directory",
)


def _is_permanent_error(reason: str) -> bool:
    low = reason.lower()
    return any(marker in low for marker in _PERMANENT_ERROR_MARKERS)


def _fmt_issue_summary(label: str, items: list[str]) -> str:
    """Trecho ', N label: a; b; c ... (+k)' para o last_run_message."""
    if not items:
        return ""
    out = f", {len(items)} {label}: {'; '.join(items[:3])}"
    if len(items) > 3:
        out += f" ... (+{len(items) - 3})"
    return out


def _parse_rclone_errors(stderr: str) -> dict[str, str]:
    """Mapeia path → motivo real a partir do stderr do rclone.

    Sem isto o motivo (sizes differ, 421, permissão) fica só no journald e o
    usuário vê apenas "não baixado pelo rclone" em last_run_message.
    """
    reasons: dict[str, str] = {}
    for line in stderr.splitlines():
        m = _RCLONE_ERROR_RE.match(line.strip())
        if not m:
            continue
        path = m.group("path")
        # "Attempt 2/3 failed with 4 errors and" é um agregado do run, não um arquivo.
        if path.startswith("Attempt "):
            continue
        reason = m.group("reason").strip()
        if len(reason) > _MAX_REASON_LEN:
            reason = reason[:_MAX_REASON_LEN] + "…"
        # A primeira ocorrência é a mais informativa: as seguintes são retries.
        reasons.setdefault(_RCLONE_PARTIAL_RE.sub("", path), reason)
    return reasons


_LOCAL_DISK_ERROR_RE = re.compile(
    r"input/output error|read-only file system|no such device", re.IGNORECASE)


async def _download_batch(
    queue: asyncio.Queue,
    batch: list[RcloneFileEntry],
    remote_name: str,
    remote_path: str,
    errors: list,
    done_before: int,
    total_dl: int,
    unavailable: list | None = None,
) -> None:
    """Baixa um lote em staging, calcula hash, e enfileira cada arquivo.

    Arquivos que falham por permissão/atalho vão para `unavailable` em vez de
    `errors`: não bloqueiam o status "done" da versão (nenhum retry os traria)
    e são enfileirados como ("miss", entry) para que o walk consiga fechar o
    diretório dono deles.
    """
    volume, ssd = await asyncio.to_thread(_pick_write_target)
    # Staging e temporários ficam onde o conteúdo vai ser gravado: no mesmo FS o
    # move do staging para o tmp é um rename. É também o que mantém um lote longe
    # de um disco fora do ar.
    write_dir = ssd if ssd is not None else volume
    with storage.watch_io():
        staging = Path(tempfile.mkdtemp(dir=write_dir, prefix="_rclone_stage_"))
    ff_path = Path(f"{staging}.files")
    batch_bytes = sum(e.size for e in batch)
    log.info(
        f"[rclone-runner] baixando lote de {len(batch)} arquivo(s) "
        f"({_fmt_size(batch_bytes)}) "
        f"[{done_before + 1}-{done_before + len(batch)}/{total_dl}]"
    )
    try:
        ff_path.write_text(
            "".join(e.path + "\n" for e in batch), encoding="utf-8"
        )
        rc, err = await _bulk_copy(remote_name, remote_path, ff_path, staging)
        if rc != 0 and "sizes differ" in err:
            # Packages do macOS no iCloud (.pages/.numbers/.playgroundbook/
            # .xcodeproj): a API reporta o tamanho descompactado do bundle, mas
            # o download entrega o zip — o rclone compara, acha que corrompeu e
            # descarta o arquivo. Só neste caso relaxamos a verificação; nos
            # demais backends ela protege contra download truncado.
            log.warning(
                "[rclone-runner] tamanho divergente no lote (package iCloud?) "
                "— repetindo com --ignore-size"
            )
            rc, err = await _bulk_copy(
                remote_name, remote_path, ff_path, staging, ignore_size=True
            )
        if rc != 0:
            # Falha parcial é possível: o rclone pode ter copiado alguns
            # arquivos antes do erro. Seguimos e tratamos os ausentes abaixo.
            log.warning(f"[rclone-runner] rclone copy do lote retornou {rc}: {err}")
            # Quem grava aqui é o rclone, então a falha do disco chega como texto.
            if _LOCAL_DISK_ERROR_RE.search(err):
                storage.note_io_error(OSError(errno.EIO, "rclone copy"))

        reasons = _parse_rclone_errors(err) if rc != 0 else {}
        for entry in batch:
            staged = staging / entry.path
            if not staged.is_file():
                reason = reasons.get(entry.path) or (
                    "não baixado pelo rclone (verifique permissão/atalho)"
                )
                msg = f"{entry.path}: {reason}"
                if unavailable is not None and _is_permanent_error(reason):
                    unavailable.append(msg)
                    log.warning(f"[rclone-runner] ignorado (permanente) — {msg}")
                    await queue.put(("miss", entry))
                    continue
                errors.append(msg)
                log.error(f"[rclone-runner] {msg}")
                continue
            # Move para arquivo plano no volume (rename barato, mesmo FS) e
            # libera o staging logo em seguida.
            with storage.watch_io():
                _fd, _tmp = tempfile.mkstemp(dir=write_dir, prefix="_rclone_tmp_")
                os.close(_fd)
                tmp_path = Path(_tmp)
                shutil.move(str(staged), str(tmp_path))
            try:
                sha256, size = await asyncio.to_thread(_hash_file, tmp_path)
            except Exception as e:
                tmp_path.unlink(missing_ok=True)
                errors.append(f"{entry.path}: {e}")
                log.error(f"[rclone-runner] Erro ao ler {entry.path}: {e}")
                continue
            await queue.put(("file", entry, tmp_path, sha256, size, volume, ssd))
    finally:
        ff_path.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)


async def _producer(
    queue: asyncio.Queue,
    all_files: list[RcloneFileEntry],
    prev_files: dict,
    remote_name: str,
    remote_path: str,
    errors: list,
    abort: asyncio.Event,
    unavailable: list | None = None,
) -> None:
    total = len(all_files)

    # Particiona em "sem alteração" (skip por mtime) e "a baixar".
    to_download: list[RcloneFileEntry] = []
    for i, entry in enumerate(all_files, 1):
        prev = prev_files.get(entry.path)
        if prev and prev[0] == entry.mtime:
            if total >= 10 and (i == 1 or i % max(1, total // 4) == 0 or i == total):
                log.info(f"[rclone-runner] [{i}/{total}] sem alteração — {entry.path}")
            await queue.put(("skip", entry, prev[1]))
        else:
            to_download.append(entry)

    total_dl = len(to_download)
    log.info(
        f"[rclone-runner] {total - total_dl} sem alteração, "
        f"{total_dl} a baixar em lotes"
    )

    try:
        done = 0
        batch: list[RcloneFileEntry] = []
        batch_bytes = 0
        for entry in to_download:
            if abort.is_set():
                break
            batch.append(entry)
            batch_bytes += entry.size
            if len(batch) >= _BATCH_MAX_FILES or batch_bytes >= _BATCH_MAX_BYTES:
                await _download_batch(
                    queue, batch, remote_name, remote_path, errors, done, total_dl,
                    unavailable,
                )
                done += len(batch)
                batch = []
                batch_bytes = 0
        if batch and not abort.is_set():
            await _download_batch(
                queue, batch, remote_name, remote_path, errors, done, total_dl,
                unavailable,
            )
    finally:
        await queue.put(None)


async def _consumer(
    queue: asyncio.Queue,
    version_id: int,
    enc_key: bytes | None,
    errors: list,
) -> tuple[int, int, int]:
    processed = 0
    skipped   = 0
    bytes_dl  = 0

    while True:
        item = await queue.get()
        if item is None:
            break

        kind = item[0]

        if kind == "miss":
            # Indisponível em definitivo (permissão/atalho): já contabilizado em
            # `unavailable` pelo _download_batch. Só não entra em processed.
            continue

        if kind == "skip":
            _, entry, sha256 = item
            try:
                await asyncio.to_thread(
                    _register_version_file_sync, version_id, entry, sha256
                )
                processed += 1
                skipped   += 1
            except Exception as e:
                errors.append(f"{entry.path}: {e}")
                log.error(f"[rclone-runner] Erro ao registrar skip {entry.path}: {e}")
            continue

        _, entry, tmp_path, sha256, size, volume, ssd = item
        tmp_path = Path(tmp_path)
        try:
            await asyncio.to_thread(
                _process_file_sync,
                version_id, entry, tmp_path, sha256, size, volume, enc_key, ssd,
            )
            processed += 1
            bytes_dl  += size
        except Exception as e:
            tmp_path.unlink(missing_ok=True)
            msg = f"{entry.path}: {e}"
            errors.append(msg)
            log.error(f"[rclone-runner] Erro ao processar {msg}")

    return processed, skipped, bytes_dl


# ---------------------------------------------------------------------------
# Entry point principal
# ---------------------------------------------------------------------------

def _release_connection(db) -> None:
    """Encerra a transação da Session antes de um await longo (listagem, download).

    A Session do job vive o run inteiro, e qualquer leitura (db.refresh, query,
    atributo expirado) abre uma transação que só termina no próximo commit. Sem
    isto ela ficava "idle in transaction" por horas durante a listagem e os
    downloads: o PostgreSQL com idle_in_transaction_session_timeout derrubava a
    conexão ("SSL connection has been closed unexpectedly") e o job falhava no
    commit final. Com a transação encerrada, a conexão volta ao pool e é
    re-testada (pool_pre_ping) ao ser usada de novo.

    O commit expira os objetos ORM: quem chama captura antes, em variáveis
    locais, o que o trecho longo precisa — ler um atributo expirado depois
    reabriria a transação.
    """
    db.commit()


def _record_run_without_version(db, status: str, summary: str) -> None:
    """Registra na Atividade um run rclone que terminou sem criar BackupVersion
    (pulado por remote ocupado, ou falha antes da versão). A Atividade só mostra
    versões e MaintenanceJobs — sem este registro o run não aparecia lá."""
    now = datetime.now().astimezone().replace(tzinfo=None)
    db.add(MaintenanceJob(job_type="rclone-backup", status=status,
                          started_at=now, finished_at=now, summary=summary))
    db.commit()
    invalidate_activity()


def _parent_dir(path: str) -> str:
    """Diretório dono de um path do walk — mesma regra de list_dir_one_level."""
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _supersede_running_versions(db, label: str) -> int:
    """Marca como incomplete as versões 'running' do label (run anterior
    interrompido). Não faz commit.

    finished_at é gravado junto: a tela de atividade filtra versões recentes por
    finished_at, e sem ele a versão interrompida nunca aparecia lá."""
    n = db.query(BackupVersion).filter(
        BackupVersion.backup_label == label,
        BackupVersion.status == "running",
    ).update({
        "status": "incomplete",
        "finished_at": datetime.now().astimezone().replace(tzinfo=None),
    }, synchronize_session=False)
    if n:
        log.info(f"[rclone-runner] {label}: {n} versão(ões) running de run anterior → incomplete")
    return n


async def run_rclone_backup_job(job_id: int) -> None:
    """Entry point: detecta o backend e despacha para a estratégia adequada.

    - iCloud Photos (iclouddrive/photos): walk incremental resumível.
    - demais backends (OneDrive, GDrive, iCloud Drive): listagem recursiva única
      + download em lote (muito mais rápido onde a listagem recursiva funciona).
    """
    db = SessionLocal()
    job: RcloneBackupJob | None = None
    last_version_id: int | None = None
    try:
        job = db.get(RcloneBackupJob, job_id)
        if not job:
            log.error(f"[rclone-runner] Job {job_id} não encontrado")
            return

        # Descartado (não enfileirado) quando o remote já está ocupado: um run
        # agendado que espera horas pelo manual dispararia fora da janela e,
        # pior, em cima do run seguinte. O cron volta no próximo horário.
        if is_remote_busy(job.remote_name):
            msg = (f"Job {job_id} ({job.display_name}) ignorado — já há um backup em "
                   f"andamento no remote {job.remote_name!r}")
            log.warning(f"[rclone-runner] {msg}")
            # Sem versão criada, o run pulado não apareceria na Atividade.
            _record_run_without_version(db, "skipped", msg)
            return

        with _remote_slot(job.remote_name, job_id):
            # Maior id de versão antes do run: se ele falhar sem criar versão
            # nenhuma (ex.: _remote_config), o except registra um MaintenanceJob.
            last_version_id = db.query(func.max(BackupVersion.id)).scalar() or 0
            log.info(
                f"[rclone-runner] Iniciando job {job_id}: "
                f"{job.remote_name}:{job.remote_path} → {job.target_label}"
            )
            job.last_run_at      = datetime.now().astimezone().replace(tzinfo=None)
            job.last_run_status  = "running"
            job.last_run_message = None
            db.commit()
            invalidate_activity()

            # Garante que o BackupID (label) existe — e fora da lixeira: um run
            # agendado num label excluído por usuário o reativa (as versões
            # antigas continuam na lixeira), senão gravaria versões invisíveis.
            _b = db.query(BackupID).filter(BackupID.label == job.target_label).first()
            if not _b:
                db.add(BackupID(label=job.target_label, client_name="rclone"))
                db.commit()
            elif _b.status == TRASHED_STATUS:
                _b.status, _b.trashed_at, _b.trashed_by = "active", None, None
                db.commit()

            remote_name = job.remote_name
            _release_connection(db)
            cfg = await _remote_config(remote_name)
            strategy = job.strategy or "auto"
            use_walk = strategy == "walk" or (strategy == "auto" and _uses_walk(cfg))
            if use_walk:
                log.info(
                    f"[rclone-runner] Estratégia: walk incremental "
                    f"(strategy={strategy}, backend {cfg.get('type', '?')}/{cfg.get('service', '?')})"
                )
                await _run_walk_strategy(job, db)
            else:
                log.info(
                    f"[rclone-runner] Estratégia: listagem recursiva "
                    f"(strategy={strategy}, backend {cfg.get('type', '?')})"
                )
                await _run_fast_strategy(job, db)

    except Exception as e:
        log.exception(f"[rclone-runner] Job {job_id} falhou: {e}")
        db.rollback()
        if job:
            try:
                job.last_run_status  = "error"
                job.last_run_message = str(e)
                db.commit()
                # Falha antes de criar a versão (config do remote, BackupID...):
                # sem isto o erro só aparecia na página do rclone, não na Atividade.
                if last_version_id is not None and not db.query(BackupVersion.id).filter(
                    BackupVersion.backup_label == job.target_label,
                    BackupVersion.id > last_version_id,
                ).first():
                    _record_run_without_version(
                        db, "error", f"Job {job_id} ({job.display_name}) falhou antes de "
                                     f"criar a versão: {e}")
                invalidate_activity()
            except Exception:
                log.exception(f"[rclone-runner] Job {job_id}: falha ao registrar o erro")
    finally:
        db.close()


async def _run_walk_strategy(job: RcloneBackupJob, db) -> None:
    """Walk incremental resumível (iCloud Photos)."""
    version: BackupVersion | None = None
    try:
        # Marca 'running' órfãos como incomplete ANTES de selecionar o resume,
        # para que um run anterior interrompido (com checkpoint) seja retomável.
        _supersede_running_versions(db, job.target_label)
        db.commit()

        # Resume na MESMA versão se houver checkpoint pendente; senão cria nova.
        # Reusar a versão é o que torna a listagem resumível: diretórios já
        # concluídos (done_dirs) não são re-listados nem re-registrados.
        resume_version = (
            db.query(BackupVersion)
            .filter(
                BackupVersion.backup_label == job.target_label,
                BackupVersion.status.in_(["incomplete", "failed"]),
                BackupVersion.progress_json.isnot(None),
            )
            .order_by(BackupVersion.version_key.desc())
            .first()
        )

        if resume_version is not None:
            done_dirs, pending, resume_count = _load_checkpoint(resume_version)

            if resume_count >= _MAX_RESUMES:
                # Muitos resumes sem concluir — abandona esta versão e cria nova.
                resume_version.status = "failed"
                resume_version.progress_json = None   # sai do pool de resumáveis
                resume_version.finished_at = datetime.now().astimezone().replace(tzinfo=None)
                db.commit()
                log.warning(
                    f"[rclone-runner] Versão {resume_version.version_key} abandonada após "
                    f"{resume_count} resumes sem concluir — criando versão nova"
                )
                version_key = _unique_version_key(db, job.target_label)
                version = BackupVersion(
                    backup_label=job.target_label, version_key=version_key, status="running",
                )
                db.add(version)
                db.commit()
                done_dirs, pending, resume_count = set(), [""], 0
            else:
                version = resume_version
                resume_count += 1
                version.status = "running"
                db.commit()
                log.info(
                    f"[rclone-runner] Retomando versão {version.version_key} "
                    f"(resume {resume_count}/{_MAX_RESUMES})"
                )
        else:
            version_key = _unique_version_key(db, job.target_label)
            version = BackupVersion(
                backup_label=job.target_label, version_key=version_key,
                status="running",
            )
            db.add(version)
            db.commit()
            done_dirs, pending, resume_count = set(), [""], 0
        db.refresh(version)

        enc_key = storage.encryption_key if storage.ENCRYPTION_ENABLED else None

        # Baseline de skip-por-mtime: última versão concluída (done).
        prev_files: dict[str, tuple[float, str]] = {}
        prev_done = (
            db.query(BackupVersion)
            .filter(
                BackupVersion.backup_label == job.target_label,
                BackupVersion.status == "done",
            )
            .order_by(BackupVersion.version_key.desc())
            .first()
        )
        if prev_done:
            for vf in db.query(VersionFile).filter(VersionFile.version_id == prev_done.id).all():
                prev_files[vf.original_path] = (vf.mtime, vf.sha256)
            log.info(
                f"[rclone-runner] {len(prev_files)} arquivo(s) na versão anterior "
                "para comparação de mtime"
            )

        # Arquivos JÁ registrados nesta versão (de sessões de resume anteriores):
        # pulados sem re-baixar mesmo que o diretório seja re-listado.
        this_version_paths: set[str] = {
            vf.original_path
            for vf in db.query(VersionFile.original_path)
            .filter(VersionFile.version_id == version.id)
            .all()
        }

        if not pending:
            pending = [""]   # safety: checkpoint vazio — recomeça da raiz
        discovered: set[str] = done_dirs | set(pending)
        if this_version_paths:
            log.info(
                f"[rclone-runner] resume: {len(this_version_paths)} arquivo(s) já nesta "
                f"versão, {len(done_dirs)} diretório(s) concluído(s), "
                f"{len(pending)} pendente(s)"
            )

        errors: list[str] = []
        unavailable: list[str] = []   # permissão/atalho — não impedem "done"
        failed_dirs: list[str] = []   # diretórios com erro — re-tentados no resume
        downloaded_total = 0
        bytes_total      = 0
        skipped_total    = 0
        processed_total  = 0

        t_start = time.monotonic()
        t_last_progress = t_start
        log.info(
            f"[rclone-runner] Walk iniciado: {job.remote_name}:{job.remote_path or '/'} "
            f"— {len(pending)} dir(s) na fila, {len(done_dirs)} já concluído(s)"
        )
        # [EXPERIMENTO v2] pipeline de 3 estágios com fila de ARQUIVOS (não de
        # diretórios): o walker varre e enfileira arquivo por arquivo, o
        # batcher agrupa até _BATCH_MAX_FILES (250) — cruzando diretórios
        # livremente — e baixa via _download_batch/_bulk_copy (as MESMAS
        # funções que o caminho rápido já usa, sem alteração). Os helpers
        # _*_sync que rodam via to_thread abrem a própria Session — nada
        # cruza a Session do event loop com threads. Valores usados dentro
        # do pipeline são capturados como planos (strings/int) ANTES do
        # TaskGroup: objetos ORM presos à Session `db` expiram a cada commit
        # e um lazy-load cross-coroutine corromperia o estado da Session.
        remote_name = job.remote_name
        remote_path = job.remote_path
        version_id  = version.id
        excludes    = job_excludes(job.exclude_paths)
        if excludes:
            log.info(f"[rclone-runner] Pastas excluídas do job: {excludes}")
        _release_connection(db)

        # Filas limitadas: sem maxsize o lister enfileirava o remote inteiro em
        # memória enquanto o consumer (que grava no banco) não vazava. O pipeline
        # é linear — lister → batcher → consumer, sem ciclo —, então bloquear no
        # put() só aplica backpressure; e como tudo roda sob o TaskGroup abaixo,
        # uma falha em qualquer etapa cancela os put() pendentes em vez de travar.
        # process_queue recebe do _download_batch, igual à fila do caminho rápido.
        file_queue: asyncio.Queue = asyncio.Queue(maxsize=_WALK_QUEUE_SIZE)
        process_queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_SIZE)
        dir_total: dict[str, int] = {}        # arquivos esperados por diretório
        dir_done_count: dict[str, int] = {}   # arquivos já registrados com sucesso

        def _pop_next_listable() -> str | None:
            """Só mexe em estruturas em memória — nunca toca no banco."""
            while pending:
                rel_dir = pending.pop(0)
                if rel_dir in done_dirs:
                    continue
                basename = rel_dir.rsplit("/", 1)[-1] if rel_dir else ""
                if basename in _ONEDRIVE_PROTECTED_FOLDERS or basename in _ICLOUD_PHOTOS_PROTECTED_FOLDERS:
                    log.info(f"[rclone] pasta protegida ignorada (fila do checkpoint): {rel_dir!r}")
                    done_dirs.add(rel_dir)   # persistido pelo consumer no próximo save
                    continue
                if excludes and _is_excluded(rel_dir, excludes):
                    log.info(f"[rclone] pasta excluída no job ignorada: {rel_dir!r}")
                    done_dirs.add(rel_dir)
                    continue
                return rel_dir
            return None

        async def _lister_loop() -> None:
            """Producer sequencial (não precisa de paralelismo próprio —
            listar é barato, o gargalo sempre foi download/registro): varre
            diretório por diretório, particiona skip/changed e empurra cada
            ARQUIVO na fila — sem acumular lote aqui, isso é trabalho do
            _batcher_loop, pra não bloquear a listagem esperando download."""
            nonlocal skipped_total, processed_total
            while True:
                rel_dir = _pop_next_listable()
                if rel_dir is None:
                    break
                try:
                    files, subdirs = await list_dir_one_level(
                        remote_name, remote_path, rel_dir
                    )
                except Exception as e:
                    errors.append(f"{rel_dir or '/'} (listagem): {e}")
                    log.error(f"[rclone-runner] Erro ao listar {rel_dir or '/'}: {e}")
                    if rel_dir not in failed_dirs:
                        failed_dirs.append(rel_dir)
                    continue
                for sub in subdirs:
                    if sub not in discovered:
                        discovered.add(sub)
                        pending.append(sub)

                # iCloud Photos pode devolver dois itens com o mesmo nome no
                # mesmo diretório. Só um chega ao staging (mesmo path), e o
                # outro deixava o diretório sem fechar — versão "incomplete"
                # que só fechava no re-run. Fica o primeiro; o resto é reportado.
                seen: set[str] = set()
                dups: list[str] = []
                unique_files: list[RcloneFileEntry] = []
                for entry in files:
                    if entry.path in seen:
                        dups.append(entry.path)
                        continue
                    seen.add(entry.path)
                    unique_files.append(entry)
                if dups:
                    log.warning(
                        f"[rclone-runner] {len(dups)} nome(s) duplicado(s) em "
                        f"{rel_dir or '/'} — só um de cada pode ser salvo"
                    )
                    unavailable.extend(f"{p}: nome duplicado no remote" for p in dups)

                changed: list[RcloneFileEntry] = []
                skip_entries: list[RcloneFileEntry] = []
                for entry in unique_files:
                    if entry.path in this_version_paths:
                        # já registrado nesta versão (resume anterior) — nem
                        # conta pro dir_total, não precisa esperar por ele.
                        skipped_total   += 1
                        processed_total += 1
                        continue
                    prev = prev_files.get(entry.path)
                    if prev and prev[0] == entry.mtime:
                        skip_entries.append(entry)
                    else:
                        changed.append(entry)

                dir_total[rel_dir] = len(skip_entries) + len(changed)
                if dir_total[rel_dir] == 0:
                    done_dirs.add(rel_dir)   # nada a esperar deste diretório
                else:
                    for entry in skip_entries:
                        await file_queue.put(("skip", rel_dir, entry))
                    for entry in changed:
                        await file_queue.put(("dl", rel_dir, entry))

                if files or subdirs:
                    log.info(
                        f"[rclone-runner] listado {rel_dir or '/'}: {len(files)} arquivo(s), "
                        f"{len(subdirs)} subpasta(s) — {len(pending)} dir(s) na fila"
                    )
            await file_queue.put(None)   # sentinela — sinaliza fim pro batcher

        async def _batcher_loop() -> None:
            """Agrupa até _BATCH_MAX_FILES/_BATCH_MAX_BYTES arquivos — de
            QUALQUER diretório — e baixa via _download_batch (reaproveitado
            do caminho rápido, sem alteração nenhuma). 'skip' passa direto
            pro consumer, sem download.

            Sem timeout de inatividade, o flush só dispara ao encher o lote
            ou no fim do walk inteiro — como a listagem do iCloud Photos é
            lenta/rate-limited, isso deixava arquivos já descobertos parados
            esperando em vez de baixar continuamente."""
            batch: list[RcloneFileEntry] = []
            batch_bytes = 0
            total_dl = 0

            async def _flush() -> None:
                nonlocal batch, batch_bytes, total_dl
                if not batch:
                    return
                await _download_batch(
                    process_queue, batch, remote_name, remote_path,
                    errors, total_dl, total_dl + len(batch), unavailable,
                )
                total_dl += len(batch)
                batch, batch_bytes = [], 0

            while True:
                try:
                    item = await asyncio.wait_for(file_queue.get(), timeout=_BATCH_IDLE_FLUSH)
                except TimeoutError:
                    await _flush()   # lister lento — baixa o parcial em vez de esperar
                    continue
                if item is None:
                    break
                kind, rel_dir, entry = item
                if kind == "skip":
                    await process_queue.put(("skip", rel_dir, entry))
                    continue
                batch.append(entry)
                batch_bytes += entry.size
                if len(batch) >= _BATCH_MAX_FILES or batch_bytes >= _BATCH_MAX_BYTES:
                    await _flush()
            await _flush()
            await process_queue.put(None)   # sentinela — sinaliza fim pro consumer

        async def _walk_consumer_loop() -> None:
            """Único dono da sessão do banco: dedupe/store/encrypt/replicate/
            registra (hash já feito pelo batcher), rastreia conclusão por
            diretório via contagem (dir_done_count vs dir_total, não por
            chamada de rclone) e faz checkpoint periódico."""
            nonlocal skipped_total, processed_total, downloaded_total
            nonlocal bytes_total, t_last_progress
            t_last_checkpoint = t_start

            def _mark_dir_progress(rel_dir: str) -> None:
                dir_done_count[rel_dir] = dir_done_count.get(rel_dir, 0) + 1
                if dir_done_count[rel_dir] >= dir_total.get(rel_dir, -1):
                    done_dirs.add(rel_dir)

            while True:
                item = await process_queue.get()
                if item is None:
                    break

                if item[0] == "miss":
                    # Arquivo que nunca vai vir (permissão/atalho). Conta como
                    # resolvido para o diretório: sem isso ele nunca bate
                    # dir_total, cai em failed_dirs na reconciliação e prende a
                    # versão em "incomplete" para sempre.
                    _, entry = item
                    _mark_dir_progress(_parent_dir(entry.path))
                    continue

                if item[0] == "skip":
                    _, rel_dir, entry = item
                    try:
                        await asyncio.to_thread(
                            _register_version_file_sync,
                            version_id, entry, prev_files[entry.path][1],
                        )
                        skipped_total   += 1
                        processed_total += 1
                        this_version_paths.add(entry.path)
                        _mark_dir_progress(rel_dir)
                    except Exception as e:
                        errors.append(f"{entry.path}: {e}")
                        log.error(f"[rclone-runner] Erro ao registrar skip {entry.path}: {e}")
                else:
                    _, entry, tmp_path, sha256, size, volume, ssd = item
                    tmp_path = Path(tmp_path)
                    rel_dir = _parent_dir(entry.path)
                    try:
                        await asyncio.to_thread(
                            _process_file_sync,
                            version_id, entry, tmp_path, sha256, size, volume, enc_key, ssd,
                        )
                        downloaded_total += 1
                        bytes_total      += size
                        processed_total  += 1
                        this_version_paths.add(entry.path)
                        _mark_dir_progress(rel_dir)
                    except Exception as e:
                        tmp_path.unlink(missing_ok=True)
                        errors.append(f"{entry.path}: {e}")
                        log.error(f"[rclone-runner] Erro ao processar {entry.path}: {e}")

                _tnow = time.monotonic()
                # Checkpoint por tempo, não por contagem de itens — desacopla
                # o custo do save da vazão da fila (que agora anda rápido e
                # de forma irregular, em rajadas de lote).
                if _tnow - t_last_checkpoint >= _CHECKPOINT_INTERVAL:
                    t_last_checkpoint = _tnow
                    await asyncio.to_thread(
                        _save_checkpoint_sync, version_id, set(done_dirs),
                        pending + failed_dirs, resume_count,
                    )

                if _tnow - t_last_progress >= 60:
                    t_last_progress = _tnow
                    log.info(
                        f"[rclone-runner] Progresso: {processed_total} processado(s), "
                        f"{downloaded_total} baixado(s), {len(done_dirs)} dir(s) ok "
                        f"— {_tnow - t_start:.0f}s"
                    )

            # Varredura final — garante que o último lote parcial é persistido.
            await asyncio.to_thread(
                _save_checkpoint_sync, version_id, set(done_dirs),
                pending + failed_dirs, resume_count,
            )

        async with asyncio.TaskGroup() as tg:
            tg.create_task(_lister_loop())
            tg.create_task(_batcher_loop())
            tg.create_task(_walk_consumer_loop())

        # Reconciliação: um erro de download dentro de um lote não aborta o
        # lote inteiro (mesmo comportamento de _download_batch: loga e
        # segue) — o diretório dono do arquivo que falhou nunca bate
        # dir_done_count == dir_total, então nunca entrou em done_dirs
        # durante o loop acima. Sem isso, ele sumiria do checkpoint em vez
        # de ser re-tentado no resume.
        for rel_dir in dir_total:
            if rel_dir not in done_dirs and rel_dir not in failed_dirs:
                log.warning(
                    f"[rclone-runner] {rel_dir or '/'} não fechou: "
                    f"{dir_done_count.get(rel_dir, 0)}/{dir_total[rel_dir]} arquivo(s)"
                )
                failed_dirs.append(rel_dir)

        elapsed = time.monotonic() - t_start

        if failed_dirs:
            log.warning(
                f"[rclone-runner] {len(failed_dirs)} dir(s) com falha serão re-tentados "
                f"no próximo resume: "
                + ", ".join((d or "/") for d in failed_dirs[:10])
                + (f" ... (+{len(failed_dirs) - 10})" if len(failed_dirs) > 10 else "")
            )
            # Walk percorreu tudo, mas alguns diretórios falharam → versão fica
            # 'incomplete' (resumível); o próximo run re-tenta failed_dirs.
            # finished_at precisa ser gravado aqui também: sem ele a versão fica
            # fora da tela de atividade (que filtra por finished_at) e sem duração,
            # que é justamente o caso mais comum de versão rclone incompleta.
            version.status = "incomplete"
            version.finished_at = datetime.now().astimezone().replace(tzinfo=None)
            await asyncio.to_thread(
                _save_checkpoint_sync, version_id, done_dirs, failed_dirs, resume_count
            )
        else:
            # UPDATE explícito: o checkpoint foi gravado por outra Session, então
            # na Session `db` o progress_json ainda parece None — uma atribuição
            # ORM não geraria UPDATE e o checkpoint sobreviveria no banco.
            # errors não-vazio aqui só ocorreria se algum erro escapasse do
            # rastreio por diretório acima (defensivo — nunca "done" com erro
            # pendente, pelo mesmo motivo do caminho rápido logo abaixo).
            if not errors:
                _final_status = "done"
            elif processed_total == 0:
                _final_status = "failed"
            else:
                _final_status = "incomplete"
            db.query(BackupVersion).filter(BackupVersion.id == version_id).update({
                "status": _final_status,
                "progress_json": None,   # walk concluído — limpa o checkpoint
                "finished_at": datetime.now().astimezone().replace(tzinfo=None),
            }, synchronize_session=False)
        db.commit()

        summary = (
            f"{processed_total} arquivo(s) processado(s) "
            f"({downloaded_total} baixado(s) [{_fmt_size(bytes_total)}], "
            f"{skipped_total} sem alteração) em {elapsed:.0f}s"
        )
        summary += _fmt_issue_summary("erro(s)", errors)
        summary += _fmt_issue_summary("ignorado(s) sem permissão/atalho", unavailable)
        summary += _fmt_issue_summary(
            "diretório(s) pendente(s)", [d or "/" for d in failed_dirs]
        )

        # Versão "incomplete" nunca é "success": antes um diretório que não
        # fechava sem erro registrado deixava a Atividade e a tela do rclone
        # discordando.
        job.last_run_status  = "success" if not errors and not failed_dirs else "partial"
        job.last_run_message = summary
        db.commit()
        invalidate_activity()
        version_summary.wake()  # resumo da versão para as stats
        log.info(f"[rclone-runner] Job {job.id} concluído — {summary}")

    except Exception:
        db.rollback()
        if version is not None:
            try:
                version.status      = "failed"
                version.finished_at = datetime.now().astimezone().replace(tzinfo=None)
                db.commit()
            except Exception:
                pass
        raise


async def _run_fast_strategy(job: RcloneBackupJob, db) -> None:
    """Caminho rápido: listagem recursiva única + download em lote escopado à raiz
    (OneDrive, GDrive, iCloud Drive — backends com listagem recursiva eficiente)."""
    version: BackupVersion | None = None
    try:
        # Cria BackupVersion; marca running anteriores como incomplete
        version_key = _unique_version_key(db, job.target_label)
        _supersede_running_versions(db, job.target_label)
        version = BackupVersion(
            backup_label=job.target_label, version_key=version_key, status="running"
        )
        db.add(version)
        db.commit()
        db.refresh(version)

        # Valores planos para os trechos longos (ver _release_connection).
        remote_name = job.remote_name
        remote_path = job.remote_path
        version_id  = version.id
        excludes    = job_excludes(job.exclude_paths)

        # Lista arquivos no remote. `errors` já entra aqui para receber uma
        # listagem parcial: com pastas faltando a versão precisa terminar
        # "incomplete", nunca "done".
        errors: list[str] = []
        unavailable: list[str] = []   # permissão/atalho — não impedem "done"
        log.info(f"[rclone-runner] Listando {remote_name}:{remote_path}")
        _release_connection(db)
        if excludes:
            log.info(f"[rclone-runner] Pastas excluídas do job: {excludes}")
        all_files = await list_files_recursive(
            remote_name, remote_path, errors=errors, excludes=excludes
        )
        total = len(all_files)
        total_size = sum(e.size for e in all_files)
        log.info(f"[rclone-runner] {total} arquivo(s) encontrado(s) ({_fmt_size(total_size)} total)")

        enc_key = storage.encryption_key if storage.ENCRYPTION_ENABLED else None

        # Carrega prev_files para skip por mtime (baseline = última versão done)
        prev_files: dict[str, tuple[float, str]] = {}
        prev_done = (
            db.query(BackupVersion)
            .filter(
                BackupVersion.backup_label == job.target_label,
                BackupVersion.status == "done",
            )
            .order_by(BackupVersion.version_key.desc())
            .first()
        )
        if prev_done:
            for vf in db.query(VersionFile).filter(VersionFile.version_id == prev_done.id).all():
                prev_files[vf.original_path] = (vf.mtime, vf.sha256)
            log.info(
                f"[rclone-runner] {len(prev_files)} arquivo(s) na versão anterior "
                "para comparação de mtime"
            )

        # Arquivos de versão incompleta/falha para resume
        prev_incomplete = (
            db.query(BackupVersion)
            .filter(
                BackupVersion.backup_label == job.target_label,
                BackupVersion.status.in_(["incomplete", "failed"]),
            )
            .order_by(BackupVersion.version_key.desc())
            .first()
        )
        if prev_incomplete:
            resume_files = {
                vf.original_path: (vf.mtime, vf.sha256)
                for vf in db.query(VersionFile)
                .filter(VersionFile.version_id == prev_incomplete.id)
                .all()
            }
            if resume_files:
                prev_files.update(resume_files)
                log.info(
                    f"[rclone-runner] {len(resume_files)} arquivo(s) de versão "
                    "incompleta adicionados para resume"
                )

        abort = asyncio.Event()
        queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_SIZE)

        _release_connection(db)
        t_start = time.monotonic()
        _, (processed, skipped, bytes_dl) = await asyncio.gather(
            _producer(queue, all_files, prev_files, remote_name, remote_path,
                      errors, abort, unavailable),
            _consumer(queue, version_id, enc_key, errors),
        )
        elapsed = time.monotonic() - t_start

        # "incomplete" (não "done") quando há erros mas algum progresso: uma versão
        # done vira baseline de retenção e de skip-por-mtime do próximo run — com
        # milhares de erros e um único arquivo processado, o run anterior marcava
        # "done" mesmo assim, então o próximo run pulava (por mtime) justamente os
        # arquivos que nunca chegaram a ser baixados. "incomplete" já é reconhecida
        # pelo bloco de resume acima (prev_incomplete), que soma seus arquivos à
        # baseline de skip sem tratá-la como versão íntegra.
        #
        # Falha permanente (permissão/atalho) NÃO conta aqui: está em
        # `unavailable`, não em `errors`. Re-tentar não muda nada, e o arquivo
        # que falhou nunca entra em prev_files — então ele continua sendo
        # tentado no próximo run mesmo com a versão marcada "done".
        if not errors:
            version.status = "done"
        elif processed == 0:
            version.status = "failed"
        else:
            version.status = "incomplete"
        version.finished_at = datetime.now().astimezone().replace(tzinfo=None)
        db.commit()

        downloaded = processed - skipped
        summary = (
            f"{processed}/{total} arquivo(s) processado(s) "
            f"({downloaded} baixado(s) [{_fmt_size(bytes_dl)}], {skipped} sem alteração) "
            f"em {elapsed:.0f}s"
        )
        summary += _fmt_issue_summary("erro(s)", errors)
        summary += _fmt_issue_summary("ignorado(s) sem permissão/atalho", unavailable)

        job.last_run_status  = "success" if not errors else "partial"
        job.last_run_message = summary
        db.commit()
        invalidate_activity()
        version_summary.wake()  # resumo da versão para as stats
        log.info(f"[rclone-runner] Job {job.id} concluído — {summary}")

    except Exception:
        db.rollback()
        if version is not None:
            try:
                version.status      = "failed"
                version.finished_at = datetime.now().astimezone().replace(tzinfo=None)
                db.commit()
            except Exception:
                pass
        raise

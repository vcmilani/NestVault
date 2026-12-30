"""
Shared storage state and helpers.

Extracted from main.py so that the cloud backup module can reuse
volume selection, replication, and encryption logic without
creating a circular import.
"""
import os, errno, shutil, logging, asyncio, threading, hashlib, tempfile, time
from contextlib import contextmanager
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import config

log = logging.getLogger("backup-server")

# -- Config -------------------------------------------------------------------
# Os valores vêm de config.json (ver server/config.py). Os que não exigem
# reinício são reatribuídos aqui por config.apply_runtime() quando a tela
# /settings salva — por isso as funções abaixo leem os globais, nunca cópias.
STORAGE_VOLUMES: list[Path] = [Path(p) for p in config.get("storage.dirs")]
STORAGE_DIR = STORAGE_VOLUMES[0]
# Com require_mount, um volume que mora no mesmo filesystem de / ou do SSD cache
# é um disco que não subiu (LUKS travado depois de uma queda de energia): o
# mountpoint é só um diretório vazio no rootfs. Ver _volume_mounted().
REQUIRE_MOUNT = config.get("storage.require_mount")

ENCRYPTION_ENABLED = config.get("storage.encryption_enabled")
encryption_key: bytes | None = None  # set by main.py lifespan: storage.encryption_key = ...

CHUNK_SIZE = 1024 * 1024
REPLICATION_FACTOR = config.get("storage.replication_factor")
# Fator dedicado das pastas do servidor do /cloud (ver cloud_replicas.py); 0 = o do storage.
CLOUD_REPLICATION_FACTOR = config.get("cloud.replication_factor")
# Limiar absoluto (GB) abaixo do qual um volume é considerado esgotado para escrita e para o auto-cleanup.
STORAGE_FALLBACK_THRESHOLD_GB = config.get("storage.fallback_threshold_gb")

# -- Rebalanceamento entre discos ----------------------------------------------
AUTO_REBALANCE_ENABLED = config.get("storage.auto_rebalance_enabled")
REBALANCE_CHECK_INTERVAL_MINUTES = config.get("storage.rebalance_check_interval_minutes")
# Margem sobre STORAGE_FALLBACK_THRESHOLD_GB usada como meta de espaço livre ao
# rebalancear — evita que o disco de origem volte a disparar o gatilho no ciclo seguinte.
REBALANCE_TARGET_FACTOR = 1.2

# -- SSD cache config ---------------------------------------------------------
SSD_CACHE_ENABLED = config.get("ssd_cache.enabled")
SSD_CACHE_MAX_GB  = config.get("ssd_cache.max_gb")
SSD_CACHE_IDLE_DELAY_MINUTES = config.get("ssd_cache.idle_delay_minutes")
_ssd_cache_raw    = config.get("ssd_cache.dir")
SSD_CACHE_DIR: Path | None = Path(_ssd_cache_raw) if _ssd_cache_raw else None
if SSD_CACHE_DIR:
    (SSD_CACHE_DIR / "_content").mkdir(parents=True, exist_ok=True)

# Disparada quando um volume volta de degraded: a fila SSD → HDD que se acumulou
# com os discos fora deve ser drenada já, sem esperar o idle delay do cache
# (ver main._should_process_ssd_moves). Limpa pelo worker quando a fila esvazia.
drain_requested = threading.Event()

# -- Exceptions ---------------------------------------------------------------

class StorageThresholdExceeded(Exception):
    """Todos os volumes estão abaixo de STORAGE_FALLBACK_THRESHOLD_GB."""

# -- Volume health ------------------------------------------------------------
_degraded_volumes: set[Path] = set()
# Volumes que saíram de degraded e ainda não foram re-replicados. Antes, o
# primeiro safe_disk_usage que dava certo (polling da Atividade, stats, /storage/info)
# tirava o volume do set em silêncio e o volume_health_monitor nunca via a
# recuperação — rereplicate_to_volume não rodava e o disco voltava com cópias a menos.
_recovered_volumes: set[Path] = set()
_deg_lock = threading.Lock()
# Volumes degraded por falha do próprio disco (volume → motivo). Um disco USB que
# perdeu a energia continua montado e o statvfs pode responder normalmente, então
# uma leitura de espaço que dá certo não os traz de volta: só check_volumes_once()
# os devolve, depois de um teste real de gravação. Todo volume daqui está também
# em _degraded_volumes.
_io_failed: dict[Path, str] = {}
# Motivo da última falha de cada volume degraded, para log e alerta.
_down_reason: dict[Path, str] = {}
# Ligado por note_io_error(): pede ao volume_health_monitor um teste de gravação já.
_io_error_pending = threading.Event()

# Erros que dizem que o dispositivo morreu — não que falta espaço ou permissão.
_DEAD_DISK_ERRNOS = {getattr(errno, n) for n in
                     ("EIO", "ENODEV", "ENXIO", "EROFS", "EUCLEAN", "ESTALE", "ENOTCONN")
                     if hasattr(errno, n)}
# Erros que não dizem nada sobre a saúde do disco.
_NOT_DISK_ERRNOS = {getattr(errno, n) for n in
                    ("ENOSPC", "EDQUOT", "EMFILE", "ENFILE", "ENOMEM") if hasattr(errno, n)}

# Volumes que não devem receber escrita nova (upload, réplica, move SSD → HDD,
# destino de rebalance) enquanto uma migração de disco os esvazia. Sem isso, o
# passo 2 da migração apagava da origem arquivos que chegaram depois do snapshot
# do passo 1 — com fator 1, a única cópia.
EXCLUDED_VOLUMES: set[str] = set()


def _volume_mounted(v: Path) -> bool:
    """O volume está num filesystem próprio (disco montado)?

    False quando ele não existe ou está no mesmo dispositivo de / ou do SSD
    cache — a assinatura de um disco que não subiu e cujo mountpoint é só um
    diretório do rootfs. Só é consultado com storage.require_mount ligado: num
    install de disco único o storage mora legitimamente no rootfs."""
    try:
        dev = os.stat(v).st_dev
    except OSError:
        return False
    try:
        if dev == os.stat("/").st_dev:
            return False
    except OSError:
        pass
    if SSD_CACHE_DIR is not None:
        try:
            if dev == os.stat(SSD_CACHE_DIR).st_dev:
                return False
        except OSError:
            pass
    return True


def _mark_down(v: Path, reason: str, disk_failed: bool) -> None:
    """Tira o volume de uso. disk_failed=True: só um teste de gravação o devolve."""
    with _deg_lock:
        if v not in _degraded_volumes:
            log.error(f"[volume] {v} inacessível ({reason}) — marcado como degraded")
        _degraded_volumes.add(v)
        _recovered_volumes.discard(v)
        _down_reason[v] = reason
        if disk_failed and v in STORAGE_VOLUMES:
            _io_failed[v] = reason


def _mark_up(v: Path) -> None:
    with _deg_lock:
        _io_failed.pop(v, None)
        _down_reason.pop(v, None)
        if v in _degraded_volumes:
            _degraded_volumes.discard(v)
            _recovered_volumes.add(v)


def _read_usage(v: Path):
    """shutil.disk_usage que recusa total 0: é o que um disco USB que caiu, mas
    segue montado, responde — e passava por um volume saudável e cheio."""
    usage = shutil.disk_usage(v)
    if usage.total <= 0:
        raise OSError(errno.EIO, "montado, mas com espaço total 0")
    return usage


def _error_text(e: OSError) -> str:
    return e.strerror or str(e) or e.__class__.__name__


def safe_disk_usage(v: Path):
    if v in _io_failed:
        return None
    if REQUIRE_MOUNT and not _volume_mounted(v):
        _mark_down(v, "não está montado", disk_failed=False)
        return None
    try:
        result = _read_usage(v)
    except OSError as e:
        _mark_down(v, _error_text(e), disk_failed=e.errno in _DEAD_DISK_ERRNOS)
        return None
    if v in _degraded_volumes:
        _mark_up(v)
    return result


def down_volumes() -> dict[Path, str]:
    """Volumes de storage fora do ar → motivo."""
    with _deg_lock:
        return {v: _down_reason.get(v, "inacessível")
                for v in STORAGE_VOLUMES if v in _degraded_volumes}


# -- Discos que caem montados ---------------------------------------------------

_SYS_DEV_BLOCK = Path("/sys/dev/block")


def _block_device_gone(dev: Path) -> bool:
    """`dev` (diretório do dispositivo no sysfs) sumiu, ou algum disco por baixo dele?

    LUKS/LVM: o dispositivo dm sobrevive à queda do disco USB; quem some é o slave."""
    if not dev.exists():
        return True
    if not (dev / "dm").is_dir():
        return False
    try:
        slaves = list((dev / "slaves").iterdir())
    except OSError:
        return False
    return not slaves or any(_block_device_gone(s) for s in slaves)


def _device_gone(v: Path) -> bool:
    """O volume segue montado, mas o disco não está mais no sistema? Só Linux.

    Consulta apenas o sysfs, então não acorda um HD parado. Na dúvida (btrfs e
    rede usam major 0; sem /sys) responde False."""
    if not _SYS_DEV_BLOCK.is_dir():
        return False
    try:
        dev = os.stat(v).st_dev
        if os.major(dev) == 0:
            return False
        return _block_device_gone(_SYS_DEV_BLOCK / f"{os.major(dev)}:{os.minor(dev)}")
    except OSError:
        return False


def probe_volume(v: Path) -> str | None:
    """Teste real de gravação (arquivo temporário + fsync). Motivo da falha ou None."""
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=v, prefix="_tmp_probe_")
        try:
            os.write(fd, b"nestvault")
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        return None if e.errno in _NOT_DISK_ERRNOS else _error_text(e)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return None


def note_io_error(exc: BaseException) -> None:
    """Uma cópia falhou: pede ao volume_health_monitor que teste os discos.

    Só sinaliza — não atrasa quem copiava nem decide se a culpa é da origem ou do
    destino; o teste de gravação em cada volume é que responde."""
    if not isinstance(exc, OSError) or isinstance(exc, (ConnectionError, TimeoutError)):
        return
    if exc.errno in _NOT_DISK_ERRNOS:
        return
    _io_error_pending.set()


@contextmanager
def watch_io():
    """Repassa a note_io_error() o OSError que sair do bloco (ou da função decorada)."""
    try:
        yield
    except OSError as e:
        note_io_error(e)
        raise


def _volume_problem(v: Path, probe: bool, check_content: bool) -> tuple[str, bool] | None:
    """(motivo, falha do disco?) ou None se está tudo certo. Não altera estado."""
    if REQUIRE_MOUNT and not _volume_mounted(v):
        return "não está montado", False
    try:
        _read_usage(v)
    except OSError as e:
        return _error_text(e), e.errno in _DEAD_DISK_ERRNOS
    if _device_gone(v):
        return "o disco sumiu do sistema, mas continua montado", True
    if probe:
        reason = probe_volume(v)
        if reason:
            return f"falha ao gravar: {reason}", True
    if check_content:
        # Entre o umount e o mount o caminho é uma pasta vazia no disco do sistema,
        # que passa em tudo acima. Aceitá-la mandaria as réplicas para lá.
        from database import SessionLocal
        db = SessionLocal()
        try:
            if not volume_looks_sane(v, db):
                return "responde, mas sem o conteúdo esperado (disco não montado?)", True
        finally:
            db.close()
    return None


# Um disco que trava (em vez de dar erro) não pode prender o monitor.
VOLUME_CHECK_TIMEOUT = 120.0
_check_threads: dict[Path, threading.Thread] = {}


def check_volumes_once(probe_all: bool = False) -> None:
    """Uma rodada de saúde em todos os volumes, em paralelo.

    Volume saudável só recebe teste de gravação com probe_all=True (alguma cópia
    falhou): gravar a cada minuto impediria os HDs de entrar em repouso. Volume
    fora do ar é sempre testado antes de voltar."""
    results: dict[Path, tuple[str, bool] | None] = {}

    def _run(v: Path, probe: bool, check_content: bool) -> None:
        try:
            results[v] = _volume_problem(v, probe, check_content)
        except Exception as e:
            log.exception(f"[volume] erro ao verificar {v}")
            # Sem resposta não se muda nada: só impede a volta de quem já estava fora.
            if v in _degraded_volumes:
                results[v] = (_down_reason.get(v, str(e)), v in _io_failed)

    started: dict[Path, bool] = {}  # volume → já estava fora do ar?
    for v in list(STORAGE_VOLUMES):
        running = _check_threads.get(v)
        if running is not None and running.is_alive():
            continue  # ainda preso na rodada anterior; continua fora do ar
        started[v] = v in _degraded_volumes
        t = threading.Thread(target=_run, name=f"volume-check-{v.name}", daemon=True,
                             args=(v, probe_all or started[v], v in _io_failed))
        _check_threads[v] = t
        t.start()

    deadline = time.monotonic() + VOLUME_CHECK_TIMEOUT
    for v, was_down in started.items():
        _check_threads[v].join(max(0.0, deadline - time.monotonic()))
        if _check_threads[v].is_alive():
            _mark_down(v, f"não respondeu em {VOLUME_CHECK_TIMEOUT:.0f} s", disk_failed=True)
        elif v in results:
            problem = results[v]
            if problem is not None:
                _mark_down(v, *problem)
            elif was_down:  # quem caiu durante a rodada espera a próxima
                _mark_up(v)


def healthy_volumes() -> list[Path]:
    return [v for v in STORAGE_VOLUMES if v not in _degraded_volumes]


def writable_volumes() -> list[Path]:
    """healthy_volumes() menos os volumes em migração — para escolher destino de escrita."""
    return [v for v in healthy_volumes() if str(v) not in EXCLUDED_VOLUMES]


def drain_recovered_volumes() -> list[Path]:
    """Volumes que voltaram de degraded desde a última chamada (e esvazia a lista)."""
    with _deg_lock:
        recovered = list(_recovered_volumes)
        _recovered_volumes.clear()
    return recovered


def _init_volumes() -> None:
    """Cria os diretórios dos volumes no boot — menos os de disco não montado.

    Antes era um mkdir(parents=True) incondicional: com o disco travado, ele
    recriava /mnt/diskX/... vazio no rootfs, o volume passava por saudável e as
    escritas iam para o SSD do sistema — escondidas sob o mount quando o disco
    subisse. Com require_mount, o volume entra direto em degraded e o
    volume_health_monitor o devolve quando for montado."""
    for v in STORAGE_VOLUMES:
        if REQUIRE_MOUNT and not _volume_mounted(v):
            with _deg_lock:
                _degraded_volumes.add(v)
                _down_reason[v] = "não está montado"
            log.warning(f"[volume] {v} não está montado — fora do ar até a montagem "
                        f"(backups rclone ficam no SSD cache enquanto isso)")
            continue
        try:
            v.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            if e.errno not in _DEAD_DISK_ERRNOS:
                raise
            _mark_down(v, _error_text(e), disk_failed=True)  # disco morto não impede o boot


_init_volumes()


# Amostra por volume em volume_looks_sane(). 32 é barato (32 stat()).
_SANITY_SAMPLE = 32
# Abaixo disto, "toda a amostra ausente" não é evidência de disco fora do ar:
# num volume com 1 ou 2 conteúdos é exatamente o que uma deleção legítima
# produz, e concluir "não confiável" pularia a integridade para sempre num
# install pequeno — pior que verificá-la.
_SANITY_MIN_EVIDENCE = 8


def volume_looks_sane(vol: Path, db) -> bool:
    """O volume contém, de fato, o conteúdo que o banco diz que ele contém?

    safe_disk_usage() só detecta o mountpoint sumido: ele faz um statvfs, que
    continua respondendo quando o disco está montado mas com o _content/
    ilegível, e responde sobre o ROOTFS quando o mkdir do import (linha 23)
    recriou o mountpoint de um disco que não subiu — caso em que o volume passa
    por saudável e vazio.

    A pergunta aqui é outra e não depende de estado novo em disco: o banco
    registra cópias neste volume; o volume corrobora?
    """
    from sqlalchemy import func
    from database import FileContentCopy

    expected = (
        db.query(func.count(FileContentCopy.id))
        .filter(FileContentCopy.volume_path == str(vol))
        .scalar()
    ) or 0
    if expected == 0:
        return True  # volume novo ou vazio — não há o que conferir

    # Sinal 1: o próprio _content/ não está lá, embora o banco espere cópias.
    # É a assinatura exata do disco que não subiu e teve o mountpoint recriado
    # vazio pelo mkdir do import — e não depende do tamanho da amostra, porque
    # apagar arquivos nunca apaga o diretório.
    try:
        os.stat(vol / "_content")
    except OSError as e:
        log.error(
            f"[volume] {vol} não confiável — o banco registra {expected} cópia(s) "
            f"mas {vol / '_content'} não está acessível ({e.__class__.__name__}): "
            f"disco desmontado, mountpoint recriado vazio ou diretório ilegível"
        )
        return False

    # Sinal 2: _content/ existe mas nada do que o banco registra está nele.
    # Só conclui com amostra grande (ver _SANITY_MIN_EVIDENCE).
    if expected < _SANITY_MIN_EVIDENCE:
        return True

    sample = [
        r[0] for r in db.query(FileContentCopy.stored_at)
        .filter(FileContentCopy.volume_path == str(vol))
        .limit(_SANITY_SAMPLE)
        .all()
    ]
    for p in sample:
        try:
            os.stat(p)
            return True
        except OSError:
            continue

    log.error(
        f"[volume] {vol} não confiável — o banco registra {expected} cópia(s) e "
        f"nenhuma das {len(sample)} amostradas está acessível, embora _content/ exista"
    )
    return False


def _factor(cloud: bool = False) -> int:
    """Fator configurado (0 = todos os volumes). cloud=True: o do Cloud, que nunca
    fica abaixo do fator do storage — ele só existe para proteger mais."""
    base = REPLICATION_FACTOR if REPLICATION_FACTOR > 0 else len(STORAGE_VOLUMES)
    if not cloud or not CLOUD_REPLICATION_FACTOR:
        return base
    return max(base, CLOUD_REPLICATION_FACTOR)


def target_replicas(cloud: bool = False) -> int:
    n = len(healthy_volumes())
    factor = _factor(cloud)
    if n < factor:
        log.warning(f"[replication] fator={factor} > volumes saudáveis={n}")
    return min(factor, max(1, n))


def configured_replicas(cloud: bool = False) -> int:
    """Fator de replicação configurado, limitado ao número de volumes declarados.

    Diferente de target_replicas(), NÃO encolhe quando um volume fica degraded.
    Quem decide o que APAGAR tem de usar este valor: com target_replicas(), um
    disco fora do ar baixava o alvo (2 → 1) e as cópias do disco saudável
    passavam a ser "excedentes"."""
    return max(1, min(_factor(cloud), len(STORAGE_VOLUMES)))


def expected_stored_size(plain_size: int, encrypted: bool) -> int:
    """Tamanho esperado do arquivo no disco a partir do tamanho do plaintext.
    Cifrado: base_nonce + 20 bytes de overhead (4 de comprimento + 16 de tag GCM)
    por chunk de 1 MB — formato definido em crypto.py."""
    if not encrypted:
        return plain_size
    import crypto
    n_chunks = (plain_size + crypto.CHUNK_SIZE - 1) // crypto.CHUNK_SIZE
    return crypto.NONCE_SIZE + plain_size + n_chunks * 20


def pick_volume() -> Path:
    hvols_set = set(writable_volumes())
    if not hvols_set:
        raise RuntimeError("Nenhum volume de storage disponível")

    # Memoiza a leitura de espaço: no máximo um statvfs por volume por chamada.
    # O caminho feliz continua barato (para no primeiro volume com folga, um
    # statvfs só); o que muda é o caminho de disco cheio, onde a mensagem de erro
    # relia cada volume mais 1–2 vezes — e ele é justamente o mais quente, porque
    # todo upload passa por aqui quando o storage aperta.
    _usage_cache: dict[Path, object] = {}

    def _usage(v: Path):
        if v not in _usage_cache:
            _usage_cache[v] = safe_disk_usage(v)
        return _usage_cache[v]

    # Percorre em ordem de declaração (prioridade decrescente).
    # Usa o primeiro volume que ainda tem espaço acima do limiar de esgotamento.
    for vol in STORAGE_VOLUMES:
        if vol not in hvols_set:
            continue
        usage = _usage(vol)
        if usage and usage.free > STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3:
            return vol

    # Todos os volumes abaixo do limiar — sinaliza para o call site tentar cleanup primeiro.
    free_info = ", ".join(
        f"{v.name}: {_usage(v).free / 1024**3:.1f} GB"
        for v in sorted(hvols_set)
        if _usage(v)
    )
    raise StorageThresholdExceeded(
        f"Todos os volumes abaixo de {STORAGE_FALLBACK_THRESHOLD_GB:.0f} GB ({free_info})"
    )


def pick_volume_for_size(size: int, exclude: "set[str]" = frozenset()) -> "Path | None":
    """Primeiro volume (em ordem de prioridade) que comporta `size` bytes e
    ainda fica acima do limiar de esgotamento depois da gravação. None se
    nenhum couber.

    pick_volume() só olha o espaço livre atual: serve para o upload, que grava
    na hora, mas não para quem já sabe o tamanho e precisa que ele caiba — o
    move SSD → HDD escolhia assim e batia em ENOSPC com arquivos grandes."""
    threshold = STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3
    for vol in writable_volumes():
        if str(vol) in exclude:
            continue
        usage = safe_disk_usage(vol)
        if usage and usage.free - size > threshold:
            return vol
    return None


def pick_volume_last_resort() -> Path:
    """Usado apenas quando cleanup não liberou espaço suficiente. Loga CRITICAL."""
    hvols_set = set(writable_volumes())
    if not hvols_set:
        raise RuntimeError("Nenhum volume de storage disponível")
    vol = max(hvols_set, key=lambda v: getattr(safe_disk_usage(v), "free", 0))
    usage = safe_disk_usage(vol)
    free_gb = usage.free / 1024**3 if usage else 0
    log.critical(
        f"[storage] ÚLTIMO RECURSO: escrevendo em {vol.name} ({free_gb:.2f} GB livres) "
        f"abaixo do limiar de {STORAGE_FALLBACK_THRESHOLD_GB:.0f} GB — "
        f"considere aumentar o storage ou reduzir STORAGE_FALLBACK_THRESHOLD_GB"
    )
    return vol


def content_path(sha256: str, volume: Path) -> Path:
    dest = volume / "_content" / sha256[:2] / sha256
    with watch_io():
        dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def readable_copy(db, sha256: str, what: str = "download") -> tuple["Path | None", bool]:
    """Primeira cópia legível de `sha256` fora de volumes degraded.

    Retorna (path, False) ou (None, has_degraded). has_degraded=True quando a única
    saída é uma cópia em volume degraded — recuperável (503), ao contrário de 410."""
    from database import FileContentCopy

    degraded = [str(v) for v in _degraded_volumes]
    copies = (db.query(FileContentCopy)
              .filter(FileContentCopy.sha256 == sha256)
              .filter(~FileContentCopy.volume_path.in_(degraded))
              .all())
    for copy in copies:
        p = Path(copy.stored_at)
        try:
            p.stat()
        except FileNotFoundError:
            log.error(f"[{what}] {sha256[:8]}… ausente no disco em {p}")
            continue
        except OSError as exc:
            log.error(f"[{what}] {sha256[:8]}… erro ao acessar {p}: {exc}")
            continue
        return p, False
    has_degraded = bool(degraded) and db.query(FileContentCopy).filter(
        FileContentCopy.sha256 == sha256,
        FileContentCopy.volume_path.in_(degraded),
    ).count() > 0
    return None, has_degraded


class ReplicaSourceCorrupt(Exception):
    """A origem de uma cópia não tem o conteúdo esperado — não deve ser propagada."""


def fsync_file(path: Path) -> None:
    """fsync de um arquivo já fechado: garante os bytes no disco antes do rename
    que o publica. Sem isso, uma queda de energia (Raspberry Pi em HD USB) podia
    deixar uma linha commitada apontando para um arquivo vazio ou truncado."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path: Path) -> None:
    """fsync do diretório — persiste o rename/link. Best-effort: nem todo
    sistema de arquivos ou SO permite abrir diretório para fsync."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def publish_content(tmp: Path, dest: Path) -> bool:
    """Publica `tmp` (já conferido e sincronizado) em `dest` SEM sobrescrever.

    os.link falha com FileExistsError se `dest` já existe — é o que torna a
    publicação exclusiva: de dois uploads simultâneos do mesmo sha256 novo, só
    um publica; o outro recebe False e trata como dedup. Antes, os dois moviam
    o plaintext para o mesmo caminho e cifravam no lugar — o segundo cifrava o
    ciphertext do primeiro, a verificação falhava e apagava o arquivo que o
    primeiro já tinha commitado. Devolve True se publicou (e removeu `tmp`)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(tmp, dest)
    except FileExistsError:
        return False
    tmp.unlink(missing_ok=True)
    fsync_dir(dest.parent)
    return True


@watch_io()
def copy_verified(src: Path, dest: Path, sha256: str, encrypted: bool,
                  expected_size: int | None = None) -> None:
    """Copia src → dest de forma atômica e conferida.

    Grava num temporário _tmp_ ao lado do destino (varrido pela limpeza de
    temporários) e só renomeia depois de conferir. Antes, as réplicas eram um
    copy2 direto para o caminho final: um ENOSPC no meio deixava um arquivo
    parcial no lugar definitivo, e uma origem corrompida era espalhada em
    silêncio para todas as réplicas.

    Conferência: o que foi gravado (relido do disco) tem de bater com o que foi
    lido da origem. Sem criptografia, o hash da origem também tem de ser o
    próprio sha256; com criptografia, confere o tamanho esperado (decifrar para
    re-hashear fica com o validate-integrity). Levanta ReplicaSourceCorrupt se a
    origem não confere e OSError em falha de E/S."""
    src_size = os.stat(src).st_size
    if expected_size is not None and src_size != expected_size:
        raise ReplicaSourceCorrupt(
            f"{src}: {src_size} B no disco, esperado {expected_size} B"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix="_tmp_")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        src_hash = _copy_with_sha256(src, tmp)
        if not encrypted and src_hash != sha256:
            raise ReplicaSourceCorrupt(f"{src}: sha256 da origem não confere")
        if file_sha256(tmp) != src_hash:
            raise OSError(errno.EIO, f"cópia gravada em {dest.parent} não confere com a origem")
        fsync_file(tmp)
        os.replace(tmp, dest)
        fsync_dir(dest.parent)
    finally:
        tmp.unlink(missing_ok=True)


def insert_copy_row(db, sha256: str, stored_at: str, volume_path: str) -> None:
    """Registra uma FileContentCopy tolerando o registro concorrente da mesma cópia.

    Duas réplicas do mesmo sha256 para o mesmo volume ao mesmo tempo (upload +
    /register/batch, dois jobs rclone...) batiam na unique (sha256, volume_path)
    — e o IntegrityError derrubava a transação inteira de quem chegou depois, que
    em /register/batch era o lote todo de réplicas. Os dois gravam o mesmo
    arquivo content-addressed (via os.replace), então basta uma linha."""
    from database import FileContentCopy
    db.flush()  # o INSERT abaixo não passa pelo autoflush do ORM
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as _insert
    else:  # pragma: no cover - backends suportados são só esses dois
        db.add(FileContentCopy(sha256=sha256, stored_at=stored_at, volume_path=volume_path))
        return
    db.execute(
        _insert(FileContentCopy)
        .values(sha256=sha256, stored_at=stored_at, volume_path=volume_path)
        .on_conflict_do_nothing()
    )


def ensure_replicas(sha256: str, source_path: Path, db, cloud: bool = False) -> int:
    """Cria as cópias que faltam para atingir o fator alvo (cloud=True: o do Cloud).
    Retorna quantas criou."""
    from database import FileContent, FileContentCopy
    target = target_replicas(cloud=True) if cloud else target_replicas()
    copies = db.query(FileContentCopy).filter(FileContentCopy.sha256 == sha256).all()
    vol_set = {c.volume_path for c in copies}

    target_vols = []
    for vol in writable_volumes():
        if len(copies) + len(target_vols) >= target:
            break
        if str(vol) not in vol_set:
            target_vols.append(vol)

    if not target_vols:
        return 0

    fc = db.get(FileContent, sha256)
    if fc is None:
        return 0
    encrypted = bool(fc.encrypted)
    expected = expected_stored_size(fc.size, encrypted)

    def _copy(vol):
        dest = content_path(sha256, vol)
        copy_verified(source_path, dest, sha256, encrypted, expected)
        return dest

    added = []
    with ThreadPoolExecutor(max_workers=len(target_vols)) as pool:
        futures = {pool.submit(_copy, vol): vol for vol in target_vols}
        for future in as_completed(futures):
            vol = futures[future]
            try:
                dest = future.result()
            except ReplicaSourceCorrupt as e:
                log.error(f"[replication] {sha256[:8]}… origem não confere — réplica NÃO criada em {vol}: {e}")
                continue
            except OSError as e:
                log.warning(f"[replication] Falha ao replicar {sha256[:8]}… para {vol}: {e}")
                continue
            insert_copy_row(db, sha256, str(dest), str(vol))
            added.append(str(vol))

    if added:
        log.info(f"[replication] {sha256[:8]}… → {len(added)} nova(s) cópia(s): {added}")
    return len(added)


class ContentRepairUnavailable(Exception):
    """O conteúdo precisa ser regravado, mas está cifrado e a chave não está carregada."""


class ContentVerificationFailed(Exception):
    """O arquivo gravado não decifra/re-hasheia para o sha256 esperado."""


def content_matches(path: Path, sha256: str, encrypted: bool, key: bytes | None) -> bool:
    """Decifra (se preciso) e re-hasheia `path`; True se confere com `sha256`."""
    import crypto
    h = hashlib.sha256()
    try:
        if encrypted:
            for chunk in crypto.decrypt_chunks(path, key):
                h.update(chunk)
        else:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
    except Exception:
        return False
    return h.hexdigest() == sha256


@watch_io()
def stage_content(src: Path, dest: Path, sha256: str, encrypted: bool,
                  key: bytes | None) -> None:
    """Grava `src` (plaintext) em `dest` no formato pedido, conferido e atômico.

    Consome `src`. O destino só é substituído (os.replace) depois de o arquivo
    temporário decifrar e re-hashear para `sha256`."""
    import crypto
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, staged_name = tempfile.mkstemp(dir=dest.parent, prefix="_tmp_")
    os.close(fd)
    staged = Path(staged_name)
    try:
        if encrypted:
            crypto.encrypt_stream(src, staged, key)
        else:
            shutil.move(str(src), str(staged))
        if not content_matches(staged, sha256, encrypted, key):
            raise ContentVerificationFailed(
                f"{sha256[:8]}… gravado em {dest.parent} não confere após "
                f"{'cifrar' if encrypted else 'gravar'}"
            )
        fsync_file(staged)
        os.replace(staged, dest)
        fsync_dir(dest.parent)
    finally:
        staged.unlink(missing_ok=True)
        src.unlink(missing_ok=True)


def dedup_or_repair(db, fc, tmp_path: Path, volume: Path, what: str,
                    trust_degraded: bool = False) -> "Path | None":
    """Conteúdo recebido cujo sha256 já tem FileContent: deduplica ou repara.

    Dedup exige UMA cópia legível (existência + tamanho esperado; a verificação
    profunda fica com o validate-integrity). Cópias em volume degraded nem são
    consultadas — o disco pode só estar fora do ar. Sem nenhuma legível, regrava
    o conteúdo a partir dos bytes recebidos (mesmo sha256, logo fonte válida) —
    sem apagar nada: as outras cópias, inclusive as de discos fora do ar, ficam
    como estão. Grava no formato do FileContent (fc.encrypted), que vale para
    todas as cópias, e não no da config atual.

    trust_degraded=True (rclone com todos os HDDs fora do ar): sem cópia legível
    em volume saudável, nenhuma ilegível nele e alguma em volume degraded, confia
    nela e deduplica — o disco só está travado, e reparar regravaria no SSD um
    conteúdo que já existe. O padrão False mantém o reparo, que é o que salva o
    conteúdo de um disco que morreu de vez.

    Consome `tmp_path`. Retorna o path a partir do qual criar réplicas depois do
    commit (None quando deduplicou — aí as réplicas já foram garantidas aqui).
    Compartilhado por /upload e pela ingestão do rclone."""
    from database import FileContentCopy
    sha256 = fc.sha256
    copies = db.query(FileContentCopy).filter(FileContentCopy.sha256 == sha256).all()
    degraded = {str(v) for v in _degraded_volumes}
    expected = expected_stored_size(fc.size, fc.encrypted)
    unreadable: list[str] = []
    for c in copies:
        if c.volume_path in degraded:
            continue
        try:
            stored_size = os.stat(c.stored_at).st_size
        except OSError:
            unreadable.append(f"{c.stored_at} (ausente)")
            continue
        if stored_size != expected:
            unreadable.append(f"{c.stored_at} ({stored_size} B, esperado {expected} B)")
            continue
        log.info(f"[dedup] {what} — sha256={sha256[:8]}… ({fc.size / 1024 / 1024:.2f} MB)")
        ensure_replicas(sha256, Path(c.stored_at), db)
        tmp_path.unlink(missing_ok=True)
        return None

    if trust_degraded and not unreadable and any(c.volume_path in degraded for c in copies):
        log.info(f"[dedup] {what} — sha256={sha256[:8]}… cópia(s) só em disco fora do ar — "
                 f"deduplicado sem verificação")
        tmp_path.unlink(missing_ok=True)
        return None

    log.warning(
        f"[integrity] {sha256[:8]}… nenhuma cópia legível "
        f"({len(copies)} registrada(s), {len(unreadable)} ilegível(is) em volume saudável"
        + (f": {'; '.join(unreadable)}" if unreadable else "")
        + f") — reparando com os bytes recebidos ({what})"
    )
    if fc.encrypted and encryption_key is None:
        tmp_path.unlink(missing_ok=True)
        raise ContentRepairUnavailable(
            f"Conteudo {sha256[:8]}… precisa de reparo, mas esta cifrado e a chave "
            "de criptografia nao esta carregada"
        )
    # Reaproveita a linha do próprio volume, se houver: a constraint (sha256,
    # volume_path) não permite uma segunda, e o arquivo dela está ilegível.
    own_row = next((c for c in copies if c.volume_path == str(volume)), None)
    dest = Path(own_row.stored_at) if own_row else content_path(sha256, volume)
    stage_content(tmp_path, dest, sha256, bool(fc.encrypted), encryption_key)

    if own_row is None:
        insert_copy_row(db, sha256, str(dest), str(volume))
    fc.stored_at = str(dest)
    # O conteúdo voltou a existir: sai da quarentena, senão o purge da
    # quarentena apagaria justamente a cópia recém-reparada.
    fc.quarantined_at = None
    fc.quarantine_reason = None
    db.flush()
    log.warning(f"[integrity] {sha256[:8]}… reparado a partir de {what} → {dest}")
    return dest


class ReplicationProgress:
    """Progresso de uma replicação em massa: X / Y arquivos (Z%) e bytes copiados.

    tick() é chamado a cada arquivo processado. A cada SUMMARY_EVERY segundos faz
    commit parcial (as cópias já gravadas no disco ganham sua linha no banco — se o
    processo cair no meio, o que foi feito não vira órfão nem é refeito do zero) e
    repassa a mensagem a on_progress (que atualiza o MaintenanceJob na Atividade).
    O log sai com menos frequência (LOG_EVERY) para não inundar o arquivo num job
    de horas."""

    SUMMARY_EVERY = 3.0
    LOG_EVERY = 30.0

    def __init__(self, tag: str, total: int, total_bytes: int, db, on_progress=None, prefix: str = ""):
        import time
        self._time = time.monotonic
        self.tag, self.total, self.total_bytes = tag, total, total_bytes
        self.db, self.on_progress, self.prefix = db, on_progress, prefix
        self.done = self.copies = self.skipped = self.bytes_done = 0
        self._started = self._last_summary = self._last_log = self._time()
        self.emit(force_log=True)

    def message(self) -> str:
        pct = round(self.done / self.total * 100) if self.total else 100
        msg = (f"{self.prefix}Re-replicando: {self.done} / {self.total} arquivo(s) ({pct}%)"
               f" · {fmt_bytes(self.bytes_done)} / {fmt_bytes(self.total_bytes)}")
        if self.skipped:
            msg += f" · {self.skipped} pulado(s)"
        return msg

    def tick(self, *, copies: int = 0, nbytes: int = 0, skipped: bool = False) -> None:
        self.done += 1
        self.copies += copies
        self.bytes_done += nbytes
        if skipped:
            self.skipped += 1
        now = self._time()
        if now - self._last_summary >= self.SUMMARY_EVERY:
            self.emit(force_log=now - self._last_log >= self.LOG_EVERY)

    def emit(self, force_log: bool = False) -> None:
        now = self._time()
        self.db.commit()
        msg = self.message()
        if self.on_progress:
            self.on_progress(msg)
        if force_log:
            elapsed = now - self._started
            rate = f" · {fmt_bytes(self.bytes_done / elapsed)}/s" if elapsed >= 1 and self.bytes_done else ""
            log.info(f"[{self.tag}] {msg} · {self.copies} cópia(s) criada(s){rate}")
            self._last_log = now
        self._last_summary = now


def rereplicate_all(db, on_progress=None, prefix: str = "") -> tuple[int, int]:
    """Re-replica tudo que está abaixo do fator alvo. on_progress(msg) recebe o
    progresso "Re-replicando: X / Y arquivo(s) (Z%) · bytes" periodicamente."""
    from database import FileContent, FileContentCopy, chunked
    from sqlalchemy import func
    import cloud_replicas
    target = target_replicas()
    cloud_target = target_replicas(cloud=True)
    degraded_strs = [str(d) for d in _degraded_volumes]
    # Busca pelo maior alvo (o do Cloud) e filtra cada sha256 pelo alvo dele.
    candidates = (
        db.query(FileContent.sha256, FileContent.size, func.count(FileContentCopy.id).label("cnt"))
        .outerjoin(FileContentCopy, FileContentCopy.sha256 == FileContent.sha256)
        .group_by(FileContent.sha256, FileContent.size)
        .having(func.count(FileContentCopy.id) < cloud_target)
        .all()
    )
    cloud = (cloud_replicas.cloud_sha_set(db, [sha for sha, _, cnt in candidates if cnt >= target])
             if cloud_target > target else set())
    underfilled = [(sha, size, cnt) for sha, size, cnt in candidates
                   if cnt < target or sha in cloud]
    replicated = skipped = 0
    # Bytes a copiar: (alvo - cópias atuais) × tamanho — a estimativa do que falta.
    total_bytes = sum((size or 0) * ((cloud_target if sha in cloud else target) - cnt)
                      for sha, size, cnt in underfilled)
    log.info(f"[rereplicate-all] {len(underfilled)} arquivo(s) sub-replicado(s) — alvo: {target}"
             f" — ~{fmt_bytes(total_bytes)} a copiar")
    progress = ReplicationProgress("rereplicate-all", len(underfilled), total_bytes, db, on_progress, prefix)
    sha256_list = [sha256 for sha256, _, _ in underfilled]
    source_map: dict[str, FileContentCopy] = {}
    # Em lotes (teto de parâmetros do SQLite): subir o fator de replicação deixa
    # o acervo inteiro sub-replicado de uma vez.
    for chunk in chunked(sha256_list):
        copy_query = db.query(FileContentCopy).filter(FileContentCopy.sha256.in_(chunk))
        if degraded_strs:
            copy_query = copy_query.filter(~FileContentCopy.volume_path.in_(degraded_strs))
        for copy in copy_query.all():
            if copy.sha256 not in source_map:
                source_map[copy.sha256] = copy
    for sha256, size, _ in underfilled:
        source = source_map.get(sha256)
        if not source:
            log.warning(f"[rereplicate-all] {sha256[:8]}… sem fonte acessível — pulando")
            skipped += 1
            progress.tick(skipped=True)
            continue
        added = ensure_replicas(sha256, Path(source.stored_at), db, cloud=sha256 in cloud)
        replicated += 1
        progress.tick(copies=added, nbytes=(size or 0) * added)
    progress.emit(force_log=True)
    log.info(f"[rereplicate-all] concluído — {replicated} replicado(s), {skipped} pulado(s), "
             f"{progress.copies} cópia(s) criada(s), {fmt_bytes(progress.bytes_done)} copiados")
    return replicated, skipped


def trim_copies(db, primary, copies: list, target: int) -> int:
    """Apaga as cópias legíveis de `primary` (FileContent) além de `target`.
    Não faz commit e não olha volumes degraded — quem chama decide se pode apagar.

    Só entram na conta as cópias legíveis. As ausentes/truncadas não são tocadas
    aqui (nem arquivo nem linha) — são problema de integridade, não de excesso, e
    apagá-las esconderia a evidência do validate-integrity."""
    expected = expected_stored_size(primary.size, primary.encrypted)
    readable = []
    for c in copies:
        try:
            if os.stat(c.stored_at).st_size == expected:
                readable.append(c)
        except OSError:
            pass
    if len(readable) <= target:
        return 0

    primary_path = primary.stored_at
    readable.sort(key=lambda c: c.stored_at != primary_path)
    kept = readable[:target]
    removed = 0
    for copy in readable[target:]:
        try:
            Path(copy.stored_at).unlink(missing_ok=True)
        except OSError as e:
            log.warning(f"[cleanup-excess] Falha ao deletar {copy.stored_at}: {e}")
        db.delete(copy)
        removed += 1
    # Garantir que FileContent.stored_at aponta para uma cópia ainda existente
    if primary.stored_at not in {c.stored_at for c in kept}:
        primary.stored_at = kept[0].stored_at
    return removed


def cleanup_excess_copies(db) -> int:
    """Remove cópias além do fator de replicação configurado.

    Só apaga o que é comprovadamente redundante: com algum volume degraded a
    limpeza inteira é adiada, e uma cópia só conta para o alvo se o arquivo está
    no disco com o tamanho esperado. Uma cópia ausente, truncada ou num disco que
    sumiu sem ainda ter sido marcado degraded nunca é "mantida" no lugar de uma
    cópia legível."""
    from database import FileContent, FileContentCopy, chunked
    from sqlalchemy import func
    from collections import defaultdict
    if _degraded_volumes:
        log.warning(
            f"[cleanup-excess] adiado — volume(s) degraded: "
            f"{', '.join(sorted(str(v) for v in _degraded_volumes))}"
        )
        return 0
    import cloud_replicas
    target = configured_replicas()
    cloud_target = configured_replicas(cloud=True)
    overfilled = (
        db.query(FileContent.sha256, func.count(FileContentCopy.id).label("cnt"))
        .outerjoin(FileContentCopy, FileContentCopy.sha256 == FileContent.sha256)
        .group_by(FileContent.sha256)
        .having(func.count(FileContentCopy.id) > target)
        .all()
    )
    # Conteúdo do Cloud tem alvo próprio: as cópias dele até cloud_target não são excedentes.
    cloud = (cloud_replicas.cloud_sha_set(db, [sha for sha, _ in overfilled])
             if cloud_target > target else set())
    overfilled = [(sha, cnt) for sha, cnt in overfilled
                  if cnt > (cloud_target if sha in cloud else target)]
    removed = 0
    log.info(f"[cleanup-excess] {len(overfilled)} arquivo(s) com cópias excedentes — alvo: {target}"
             + (f" (Cloud: {cloud_target})" if cloud_target > target else ""))
    sha256_list = [sha256 for sha256, _ in overfilled]
    fc_map: dict[str, FileContent] = {}
    copies_map: dict[str, list] = defaultdict(list)
    for chunk in chunked(sha256_list):  # teto de parâmetros do SQLite
        for fc in db.query(FileContent).filter(FileContent.sha256.in_(chunk)).all():
            fc_map[fc.sha256] = fc
        for copy in db.query(FileContentCopy).filter(FileContentCopy.sha256.in_(chunk)).all():
            copies_map[copy.sha256].append(copy)
    for sha256, _ in overfilled:
        primary = fc_map.get(sha256)
        if primary is None:
            continue
        removed += trim_copies(db, primary, copies_map.get(sha256, []),
                               cloud_target if sha256 in cloud else target)
    if removed:
        db.commit()
    log.info(f"[cleanup-excess] concluído — {removed} cópia(s) excedente(s) removida(s)")
    return removed


def volumes_with_free_space() -> int:
    count = 0
    for v in STORAGE_VOLUMES:
        if v in _degraded_volumes:
            continue
        u = safe_disk_usage(v)
        if u and u.free >= STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3:
            count += 1
    return count


def rebalance_sources() -> list[Path]:
    """Volumes saudáveis com espaço livre abaixo do limiar — precisam de alívio."""
    threshold_bytes = STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3
    sources = []
    for v in healthy_volumes():
        usage = safe_disk_usage(v)
        if usage and usage.free < threshold_bytes:
            sources.append(v)
    return sources


def rebalance_destinations(exclude: set = frozenset()) -> list[Path]:
    """Volumes saudáveis, fora de `exclude`, com espaço livre acima do limiar —
    na ordem de prioridade declarada em storage.dirs (mesma ordem de STORAGE_VOLUMES)."""
    threshold_bytes = STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3
    dests = []
    for v in writable_volumes():
        if v in exclude:
            continue
        usage = safe_disk_usage(v)
        if usage and usage.free > threshold_bytes:
            dests.append(v)
    return dests


def _pick_rebalance_dest(destinations: list[str], dest_free: dict[str, int], threshold_bytes: float) -> str | None:
    """Primeiro destino com espaço acima do limiar, na ordem de prioridade — mesmo
    critério de pick_volume() para uploads normais: prioridade declarada, não
    "quem tem mais espaço livre". Preenche o disco 3 até a meta antes de tocar
    no disco 4, em vez de espalhar entre os dois só porque ambos têm espaço."""
    for d in destinations:
        if dest_free[d] >= threshold_bytes:
            return d
    return None


def _remove_rebalance_source_copy(db, copy_id: int, stored_at: str, sha256: str, source_volume: str) -> Path:
    """Apaga a LINHA da cópia de origem já liberada (copiada para um destino, ou
    já replicada lá) e realinha FileContent.stored_at se ele apontava para ela.
    Devolve o caminho do arquivo, que o caller só apaga depois do commit."""
    from database import FileContent, FileContentCopy
    stale_stored_at = stored_at
    db.query(FileContentCopy).filter(FileContentCopy.id == copy_id).delete(synchronize_session=False)
    fc = db.get(FileContent, sha256)
    if fc and fc.stored_at == stale_stored_at:
        alt = (
            db.query(FileContentCopy)
            .filter(FileContentCopy.sha256 == sha256,
                    FileContentCopy.volume_path != source_volume)
            .first()
        )
        if alt:
            fc.stored_at = alt.stored_at
    return Path(stored_at)


_REBALANCE_BATCH = 50


def rebalance_disks(db, dry_run: bool = False, on_progress=None) -> dict:
    """Move o necessário (não necessariamente tudo) dos volumes abaixo do
    limiar de espaço livre para volumes com espaço sobrando, até cada origem
    atingir STORAGE_FALLBACK_THRESHOLD_GB * REBALANCE_TARGET_FACTOR de folga.

    Destinos são preenchidos em ordem de prioridade (storage.dirs), igual a
    pick_volume(): o próximo destino só recebe arquivos depois que o anterior
    na ordem de prioridade fica sem espaço acima do limiar — nunca "quem tem
    mais espaço livre agora".

    dry_run=True calcula o mesmo plano sem copiar/apagar nada — usado pelo preview.
    on_progress(msg), se informado, é chamado no início de cada origem e a cada lote
    commitado — é o que alimenta o resumo do MaintenanceJob na Atividade.
    """
    from database import FileContent, FileContentCopy
    from sqlalchemy import and_, or_

    threshold_bytes = STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3
    target_bytes = threshold_bytes * REBALANCE_TARGET_FACTOR

    sources = rebalance_sources()
    if not sources:
        return {"moved": 0, "bytes_moved": 0, "skipped": 0, "sources": [], "destinations": []}

    destinations = rebalance_destinations(exclude=set(sources))
    dest_strs = [str(d) for d in destinations]
    dest_free: dict[str, int] = {}
    for d in destinations:
        usage = safe_disk_usage(d)
        dest_free[str(d)] = usage.free if usage else 0

    moved = total_bytes_moved = total_skipped = 0
    source_reports = []

    for source in sources:
        source_str = str(source)
        usage = safe_disk_usage(source)
        free = usage.free if usage else 0

        # Candidatos em páginas keyset por (size DESC, id), não .all(): o volume de
        # origem pode ter centenas de milhares de cópias, e o loop quase sempre para
        # nas primeiras (o break sai assim que a origem atinge a folga alvo). A chave
        # composta preserva exatamente a ordem "maiores primeiro" do comportamento
        # anterior — paginar só por id moveria os maiores DE CADA PÁGINA.
        def _candidate_pages():
            last = None   # (size, id) do último candidato já visto
            while True:
                q = (
                    db.query(FileContentCopy.id, FileContentCopy.sha256,
                             FileContentCopy.stored_at, FileContent.size, FileContent.encrypted)
                    .join(FileContent, FileContent.sha256 == FileContentCopy.sha256)
                    .filter(FileContentCopy.volume_path == source_str)
                )
                if last is not None:
                    last_size, last_id = last
                    q = q.filter(or_(FileContent.size < last_size,
                                     and_(FileContent.size == last_size,
                                          FileContentCopy.id > last_id)))
                page = (q.order_by(FileContent.size.desc(), FileContentCopy.id)
                         .limit(_REBALANCE_BATCH).all())
                if not page:
                    return
                last = (page[-1].size, page[-1].id)
                yield page

        src_moved = src_bytes = src_skipped = 0
        if not dry_run:
            log.info(f"[rebalance] origem {source_str}: {fmt_bytes(free)} livres, "
                     f"alvo {fmt_bytes(target_bytes)}")
            if on_progress:
                on_progress(f"Origem {source_str}: liberando espaço "
                            f"({fmt_bytes(free)} livres, alvo {fmt_bytes(target_bytes)})")

        # Arquivos de origem já liberados no banco, à espera do commit do lote.
        # O unlink só acontece depois do commit: antes vinha antes dele, e um
        # rollback (IntegrityError de réplica concorrente, "database is locked")
        # devolvia as linhas de origem apontando para arquivos já apagados, com a
        # cópia nova no destino sem linha nenhuma — com fator 1, conteúdo perdido.
        pending_unlinks: list[Path] = []

        def _commit_batch() -> None:
            try:
                db.commit()
            except Exception:
                db.rollback()
                pending_unlinks.clear()  # os arquivos de origem continuam íntegros
                raise
            for p in pending_unlinks:
                try:
                    p.unlink(missing_ok=True)
                except OSError as e:
                    log.warning(f"[rebalance] falha ao remover {p}: {e}")
            pending_unlinks.clear()

        for copy in (c for page in _candidate_pages() for c in page):
            size = copy.size
            if free >= target_bytes or not dest_strs:
                break
            sha256 = copy.sha256
            encrypted = bool(copy.encrypted)

            existing_dest = (
                db.query(FileContentCopy.volume_path, FileContentCopy.stored_at)
                .filter(FileContentCopy.sha256 == sha256,
                        FileContentCopy.volume_path.in_(dest_strs))
                .first()
            )
            # A linha de destino só libera a origem se o arquivo dela estiver
            # íntegro — uma cópia ausente ou truncada no destino deixaria a
            # origem (talvez a única cópia real) ser apagada. trim_copies já
            # conferia; o rebalance confiava só na linha.
            if existing_dest and not dry_run and not content_matches(
                    Path(existing_dest.stored_at), sha256, encrypted, encryption_key):
                log.warning(f"[rebalance] cópia registrada em {existing_dest.volume_path} não confere "
                            f"para {sha256[:8]}… — recopiando")
                existing_dest = None

            if existing_dest:
                resolved_dest = existing_dest.volume_path
            else:
                best_dest = _pick_rebalance_dest(dest_strs, dest_free, threshold_bytes)
                if best_dest is None:
                    src_skipped += 1
                    continue
                src_path = Path(copy.stored_at)
                if not src_path.exists():
                    if not dry_run:
                        log.warning(f"[rebalance] arquivo físico ausente na origem: {src_path} — pulando")
                    src_skipped += 1
                    continue
                if not dry_run:
                    dest_path = content_path(sha256, Path(best_dest))
                    # copy_verified: temporário + rename conferido, e entende
                    # conteúdo cifrado (o hash direto do arquivo cifrado nunca
                    # batia com o sha256 — todo rebalance com criptografia pulava).
                    try:
                        copy_verified(src_path, dest_path, sha256, encrypted)
                    except ReplicaSourceCorrupt as e:
                        log.warning(f"[rebalance] origem não confere para {sha256[:8]}… — pulando: {e}")
                        src_skipped += 1
                        continue
                    except OSError as e:
                        log.warning(f"[rebalance] falha ao copiar {sha256[:8]}… para {best_dest}: {e}")
                        src_skipped += 1
                        continue
                    insert_copy_row(db, sha256, str(dest_path), best_dest)
                dest_free[best_dest] -= size
                resolved_dest = best_dest

            if not dry_run:
                detail = " (já replicado no destino — apenas liberando a origem)" if existing_dest else ""
                log.info(f"[rebalance] {copy.stored_at} ({fmt_bytes(size)}, sha256={sha256[:8]}…) "
                         f"{source_str} → {resolved_dest}{detail}")
                pending_unlinks.append(
                    _remove_rebalance_source_copy(db, copy.id, copy.stored_at, sha256, source_str))
                src_moved += 1
                if src_moved % _REBALANCE_BATCH == 0:
                    _commit_batch()
                    if on_progress:
                        on_progress(f"Origem {source_str}: {src_moved} arquivo(s) movido(s) "
                                    f"({fmt_bytes(src_bytes + size)})")
            else:
                src_moved += 1

            free += size
            src_bytes += size

        if not dry_run:
            _commit_batch()

        moved += src_moved
        total_bytes_moved += src_bytes
        total_skipped += src_skipped
        source_reports.append({
            "path": source_str,
            "free_before": usage.free if usage else 0,
            "free_after_estimate": free,
            "files_moved": src_moved,
            "bytes_moved": src_bytes,
            "skipped": src_skipped,
        })

    log.info(f"[rebalance] {moved} arquivo(s), {total_bytes_moved / 1024**3:.2f} GB "
             f"{'(simulado) ' if dry_run else ''}movido(s) de {len(sources)} origem(ns) "
             f"para {len(destinations)} destino(s)")

    return {
        "moved": moved,
        "bytes_moved": total_bytes_moved,
        "skipped": total_skipped,
        "sources": source_reports,
        "destinations": [{"path": str(d), "free_bytes": dest_free[str(d)]} for d in destinations],
    }


def rereplicate_to_volume(v: Path) -> None:
    """Re-replica para um volume que voltou de degraded. Roda no executor, disparado
    pelo volume_health_monitor sem ninguém aguardar o resultado — por isso registra
    um MaintenanceJob (senão a execução era invisível na Atividade) e captura toda
    exceção (senão ela sumia no Future descartado, sem chegar ao log)."""
    from database import SessionLocal, FileContent, FileContentCopy, MaintenanceJob
    from sqlalchemy import func
    from cache_state import invalidate_activity
    db = SessionLocal()
    mj_id = None
    try:
        log.info(f"[rereplicate] Iniciando re-replicação para {v}")
        mj = MaintenanceJob(job_type="rereplicate", status="running",
                            summary=f"Volume {v} recuperado — re-replicando...")
        db.add(mj)
        db.commit()
        mj_id = mj.id
        invalidate_activity()

        shas_on_v = {r.sha256 for r in db.query(FileContentCopy.sha256)
                     .filter(FileContentCopy.volume_path == str(v)).all()}
        # Conteúdo que ainda está só no SSD cache fica com o worker de move:
        # ele copia para o HDD e chama ensure_replicas. Re-replicar daqui ao
        # mesmo tempo duplicaria a cópia e disputaria a mesma linha.
        from database import SsdCachePendingMove
        shas_on_v |= {r.sha256 for r in db.query(SsdCachePendingMove.sha256).all()}
        import cloud_replicas
        t = target_replicas()
        t_cloud = target_replicas(cloud=True)
        candidates = [
            (sha256, size, cnt) for sha256, size, cnt in (
                db.query(FileContent.sha256, FileContent.size, func.count(FileContentCopy.id).label("cnt"))
                .outerjoin(FileContentCopy, FileContentCopy.sha256 == FileContent.sha256)
                .group_by(FileContent.sha256, FileContent.size)
                .having(func.count(FileContentCopy.id) < t_cloud)
                .all()
            )
            if sha256 not in shas_on_v
        ]
        cloud = (cloud_replicas.cloud_sha_set(db, [sha for sha, _, cnt in candidates if cnt >= t])
                 if t_cloud > t else set())
        underfilled = [(sha256, size) for sha256, size, cnt in candidates
                       if cnt < t or sha256 in cloud]
        count = 0
        skipped = 0
        aborted = None

        def _progress(msg: str) -> None:
            job = db.get(MaintenanceJob, mj_id)
            if job:
                job.summary = msg
                db.commit()
                invalidate_activity()

        progress = ReplicationProgress("rereplicate", len(underfilled),
                                       sum(size or 0 for _, size in underfilled),
                                       db, _progress, prefix=f"{v}: ")
        for (sha256, size) in underfilled:
            source = (db.query(FileContentCopy)
                      .filter(FileContentCopy.sha256 == sha256,
                              ~FileContentCopy.volume_path.in_([str(d) for d in _degraded_volumes]))
                      .first())
            fc = db.get(FileContent, sha256)
            if not source or fc is None:
                skipped += 1
                progress.tick(skipped=True)
                continue
            try:
                dest = content_path(sha256, v)
                copy_verified(Path(source.stored_at), dest, sha256, bool(fc.encrypted),
                              expected_stored_size(fc.size, bool(fc.encrypted)))
                insert_copy_row(db, sha256, str(dest), str(v))
                count += 1
                progress.tick(copies=1, nbytes=size or 0)
            except ReplicaSourceCorrupt as e:
                log.error(f"[rereplicate] {sha256[:8]}… origem não confere — pulando: {e}")
                skipped += 1
                progress.tick(skipped=True)
                continue
            except OSError as e:
                log.warning(f"[rereplicate] Erro em {v}: {e} — abortando "
                            f"({progress.done}/{progress.total} processado(s))")
                aborted = str(e)
                break
        progress.emit(force_log=True)
        if count:
            log.info(f"[rereplicate] {count} arquivo(s) re-replicados para {v}"
                     f" ({fmt_bytes(progress.bytes_done)})"
                     + (f", {skipped} pulado(s)" if skipped else ""))
        else:
            log.info(f"[rereplicate] Nenhum arquivo sub-replicado encontrado para {v}"
                     + (f" ({skipped} pulado(s))" if skipped else ""))
        mj = db.get(MaintenanceJob, mj_id)
        if mj:
            mj.status = "error" if aborted else "done"
            mj.finished_at = datetime.now()
            mj.summary = (f"{v}: {count} re-replicado(s) ({fmt_bytes(progress.bytes_done)}), "
                          f"{skipped} pulado(s) — fator alvo: {t}"
                          + (f" — abortado em {progress.done}/{progress.total}: {aborted}" if aborted else ""))
            db.commit()
    except Exception as e:
        log.exception(f"[rereplicate] erro inesperado ao re-replicar para {v}")
        db.rollback()
        mj = db.get(MaintenanceJob, mj_id) if mj_id is not None else None
        if mj:
            mj.status = "error"
            mj.finished_at = datetime.now()
            mj.summary = f"{v}: erro — {e}"
            db.commit()
    finally:
        invalidate_activity()
        db.close()


_BACKFILL_BATCH = 1000

def backfill_content_copies() -> None:
    """Cria FileContentCopy para FileContents antigos sem entrada. Processa em
    batches via NOT EXISTS para não carregar a tabela inteira na RAM no boot."""
    from database import SessionLocal, FileContent, FileContentCopy
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy import exists
    db = SessionLocal()
    try:
        count = 0
        while True:
            batch = (
                db.query(FileContent)
                .filter(~exists().where(FileContentCopy.sha256 == FileContent.sha256))
                .order_by(FileContent.sha256)
                .limit(_BACKFILL_BATCH)
                .all()
            )
            if not batch:
                break
            for fc in batch:
                p = Path(fc.stored_at)
                vol = str(p.parents[2])
                try:
                    with db.begin_nested():
                        db.add(FileContentCopy(sha256=fc.sha256, stored_at=fc.stored_at, volume_path=vol))
                    count += 1
                except IntegrityError:
                    # Upload concorrente já criou a entrada — o savepoint desfaz só
                    # esta linha. Antes, o rollback descartava o lote inteiro e o
                    # `break` deixava o resto do lote para o próximo boot.
                    continue
            db.commit()
            if len(batch) < _BACKFILL_BATCH:
                break
        if count:
            log.info(f"[backfill] {count} entrada(s) migradas para file_content_copies")
        else:
            log.info("[backfill] Nenhuma entrada para migrar — file_content_copies já atualizado")
    except Exception:
        log.exception("[backfill] Erro ao migrar entradas para file_content_copies")
    finally:
        db.close()


def _request_ssd_drain() -> None:
    """Um disco voltou: devolve à fila os moves estacionados e pede ao
    _ssd_space_monitor que drene o cache sem esperar o idle delay — o que se
    acumulou no SSD com os discos fora do ar não deve ficar lá mais que o
    necessário."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        unpark_ssd_moves(db)
    finally:
        db.close()
    drain_requested.set()
    log.info("[ssd-cache] disco de volta — drenagem do SSD cache solicitada")


async def volume_health_monitor() -> None:
    import volume_alerts
    # Corpo blindado pelo mesmo motivo do _ssd_space_monitor: uma exceção solta
    # aqui encerrava a task e volume degradado nunca mais era reavaliado.
    while True:
        # Rodada a cada 60 s, ou em até 5 s quando uma cópia falha.
        for _ in range(12):
            await asyncio.sleep(5)
            if _io_error_pending.is_set():
                break
        try:
            probe_all = _io_error_pending.is_set()
            _io_error_pending.clear()
            await asyncio.get_running_loop().run_in_executor(None, check_volumes_once, probe_all)
            # Inclui volumes que outro caminho (stats, Atividade, /storage/info)
            # já viu de volta — antes esses saíam de degraded sem re-replicação.
            recovered = drain_recovered_volumes()
            for v in recovered:
                log.info(f"[volume] {v} recuperado — iniciando re-replicação")
                asyncio.get_running_loop().run_in_executor(None, rereplicate_to_volume, v)
            if recovered and SSD_CACHE_DIR:
                await asyncio.get_running_loop().run_in_executor(None, _request_ssd_drain)
            await asyncio.get_running_loop().run_in_executor(None, volume_alerts.check)
        except Exception:
            log.exception("[volume] Erro no monitor de saúde — seguindo para o próximo ciclo")


# -- SSD cache helpers --------------------------------------------------------

def ssd_content_path(sha256: str) -> Path:
    assert SSD_CACHE_DIR is not None
    dest = SSD_CACHE_DIR / "_content" / sha256[:2] / sha256
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def ssd_cache_write_dir(db, over_budget: bool = False) -> "Path | None":
    """Returns SSD_CACHE_DIR if enabled and cache budget is not exceeded, else None.

    over_budget=True ignora ssd_cache.max_gb (mantém o piso de espaço livre): é o
    modo de contingência do rclone quando nenhum HDD está disponível — o teto
    existe para o cache não crescer à toa, não para recusar backup com os
    discos fora do ar."""
    if not SSD_CACHE_ENABLED or not SSD_CACHE_DIR:
        return None
    try:
        usage = shutil.disk_usage(SSD_CACHE_DIR)
        if usage.free < STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3:
            log.debug(
                f"[ssd-cache] SSD com menos de {STORAGE_FALLBACK_THRESHOLD_GB:.0f} GB livre — fallback para HDD"
            )
            return None
    except OSError:
        return None
    if over_budget:
        return SSD_CACHE_DIR
    from database import SsdCachePendingMove, FileContent
    from sqlalchemy import func
    used_bytes = (
        db.query(func.coalesce(func.sum(FileContent.size), 0))
        .join(SsdCachePendingMove, SsdCachePendingMove.sha256 == FileContent.sha256)
        .scalar()
    ) or 0
    if used_bytes >= SSD_CACHE_MAX_GB * 1024 ** 3:
        log.debug(f"[ssd-cache] limite de {SSD_CACHE_MAX_GB} GB atingido — fallback para HDD")
        return None
    return SSD_CACHE_DIR


def _move_placeholder_volume() -> Path:
    """Destino provisório de um move SSD → HDD criado sem nenhum HDD disponível.
    A coluna é NOT NULL; _choose_ssd_move_dest reescolhe o destino na hora de
    mover, então o valor só precisa ser um volume declarado."""
    return STORAGE_VOLUMES[0]


def register_ssd_cached_content(db, sha256: str, ssd_dest: Path,
                                hdd_volume: "Path | None") -> None:
    """Registra um conteúdo gravado no SSD cache: a cópia no SSD e a pendência
    de move para o HDD. hdd_volume=None quando nenhum HDD está disponível (os
    discos estão fora do ar) — o destino é decidido quando eles voltarem.
    Compartilhado pelo /upload e pela ingestão do rclone; não faz commit."""
    from database import FileContentCopy, SsdCachePendingMove
    assert SSD_CACHE_DIR is not None
    vol = hdd_volume if hdd_volume is not None else _move_placeholder_volume()
    db.add(FileContentCopy(sha256=sha256, stored_at=str(ssd_dest), volume_path=str(SSD_CACHE_DIR)))
    db.add(SsdCachePendingMove(
        sha256=sha256,
        ssd_path=str(ssd_dest),
        dest_volume=str(vol),
        dest_path=str(vol / "_content" / sha256[:2] / sha256),
    ))


def tmp_sweep_dirs() -> list[Path]:
    """Diretórios varridos em busca de temporários órfãos (_tmp_*, _enc_*, staging
    do rclone): os volumes de storage MAIS o diretório do SSD cache.

    O SSD cache não faz parte de STORAGE_VOLUMES, então as varreduras — startup e
    limpeza noturna — nunca olhavam para ele: um crash durante o upload ou a
    cifragem de um arquivo em staging deixava lixo permanente no SSD, invisível
    para todas as reconciliações (que partem do banco) e consumindo espaço que o
    orçamento do cache não enxerga."""
    dirs = list(STORAGE_VOLUMES)
    if SSD_CACHE_DIR and SSD_CACHE_DIR not in dirs:
        dirs.append(SSD_CACHE_DIR)
    return dirs


def fmt_bytes(n: float) -> str:
    """Formata bytes de forma legível. Helper único do servidor (era duplicado
    em db_backup, daily_digest e rclone_runner)."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def file_sha256(path: Path) -> str:
    """SHA-256 de um arquivo em chunks de 1 MB. Helper único do servidor."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# Alias retrocompatível (nome antigo usado pelos workers de SSD cache e por testes).
_file_sha256_raw = file_sha256


def _copy_with_sha256(src: Path, dst: Path) -> str:
    """Copia src → dst calculando o sha256 da origem na mesma leitura.
    Equivale a copy2 + hash da origem, mas com uma leitura a menos."""
    h = hashlib.sha256()
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while chunk := fin.read(1 << 20):
            h.update(chunk)
            fout.write(chunk)
    shutil.copystat(str(src), str(dst))
    return h.hexdigest()


# Tentativas de mover um arquivo SSD → HDD antes de estacionar a pendência.
MAX_SSD_MOVE_RETRIES = 5


def _park_ssd_move(move, reason: str) -> None:
    """Desiste de mover por ora, sem perder nada.

    A pendência fica no banco com retry_count >= MAX_SSD_MOVE_RETRIES: o worker e
    o monitor passam a ignorá-la, e a reconciliação não a recria (ela ainda
    existe). O arquivo continua no SSD como cópia registrada e legível — a falha
    é do destino, não do conteúdo. Antes, este ponto marcava como 'failed' toda
    versão que referenciava o sha256, e a limpeza noturna apagava essas versões.
    unpark_ssd_moves() devolve as pendências à fila (chamado no boot)."""
    log.error(
        f"[ssd-cache] {move.sha256[:8]}… {reason} após {move.retry_count} tentativa(s) — "
        f"move estacionado; o arquivo segue no SSD ({move.ssd_path}) e será retentado "
        f"no próximo reinício do servidor"
    )


def unpark_ssd_moves(db) -> int:
    """Devolve à fila as pendências estacionadas. Retorna quantas foram reativadas."""
    from database import SsdCachePendingMove
    n = (db.query(SsdCachePendingMove)
         .filter(SsdCachePendingMove.retry_count >= MAX_SSD_MOVE_RETRIES)
         .update({"retry_count": 0}, synchronize_session=False))
    if n:
        db.commit()
        log.info(f"[ssd-cache] {n} move(s) estacionado(s) devolvido(s) à fila")
    return n


def active_ssd_moves_query(db):
    """Pendências que o worker ainda deve tentar (exclui as estacionadas)."""
    from database import SsdCachePendingMove
    return db.query(SsdCachePendingMove).filter(
        SsdCachePendingMove.retry_count < MAX_SSD_MOVE_RETRIES
    )


def _create_pending_move_for_ssd_copy(db, ssd_copy) -> bool:
    """Cria o SsdCachePendingMove de um arquivo que está apenas no SSD.
    Devolve True se a pendência foi criada.

    Compartilhado pela recuperação de startup e pela reconciliação: antes, só a
    primeira sabia consertar esse estado, então um arquivo no SSD sem cópia no
    HDD e sem pendência ficava parado até o próximo reinício do servidor."""
    from database import FileContent, SsdCachePendingMove
    sha256 = ssd_copy.sha256
    fc = db.query(FileContent).filter(FileContent.sha256 == sha256).first()
    if fc and fc.stored_at != ssd_copy.stored_at and Path(fc.stored_at).exists():
        return False  # FileContent já aponta para um arquivo fora do SSD
    try:
        dest_volume = pick_volume()
        dest_path = content_path(sha256, dest_volume)
    except (RuntimeError, StorageThresholdExceeded, OSError):
        # Discos fora do ar ou cheios: cria a pendência com destino provisório
        # (reescolhido na hora do move) em vez de desistir — senão a
        # reconciliação reportaria o mesmo arquivo a cada ciclo durante a queda.
        # Sem mkdir: o volume pode ser um mountpoint vazio no rootfs.
        dest_volume = _move_placeholder_volume()
        dest_path = dest_volume / "_content" / sha256[:2] / sha256
        log.warning(f"[ssd-cache] {sha256[:8]}… nenhum volume HDD disponível — move pendente "
                    f"criado com destino provisório; aguardando os discos")
    db.merge(SsdCachePendingMove(
        sha256=sha256,
        ssd_path=str(ssd_copy.stored_at),
        dest_volume=str(dest_volume),
        dest_path=str(dest_path),
    ))
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        log.warning(f"[ssd-cache] {sha256[:8]}… erro ao criar move pendente: {e}")
        return False
    log.info(f"[ssd-cache] {sha256[:8]}… move pendente criado → {dest_path}")
    return True


def recover_stuck_ssd_files(db) -> int:
    """Cria SsdCachePendingMove para arquivos presos no SSD sem move pendente e sem cópia HDD.
    Chamado no startup para recuperar de uploads interrompidos."""
    if not SSD_CACHE_DIR:
        return 0
    from database import FileContentCopy, SsdCachePendingMove
    stuck = (
        db.query(FileContentCopy)
        .filter(FileContentCopy.volume_path == str(SSD_CACHE_DIR))
        .outerjoin(SsdCachePendingMove, SsdCachePendingMove.sha256 == FileContentCopy.sha256)
        .filter(SsdCachePendingMove.sha256.is_(None))
        .all()
    )
    created = 0
    for ssd_copy in stuck:
        sha256 = ssd_copy.sha256
        if not Path(ssd_copy.stored_at).exists():
            continue  # arquivo ausente — reconcile_orphaned_ssd_copies trata
        # Se já existe cópia HDD, reconcile cuida do cleanup do SSD
        hdd_copy = (
            db.query(FileContentCopy)
            .filter(FileContentCopy.sha256 == sha256,
                    FileContentCopy.volume_path != str(SSD_CACHE_DIR))
            .first()
        )
        if hdd_copy:
            continue
        # Sem cópia HDD — criar move pendente
        if _create_pending_move_for_ssd_copy(db, ssd_copy):
            created += 1
    if created:
        log.info(f"[ssd-cache] recover: {created} arquivo(s) preso(s) no SSD recuperado(s)")
    return created


def reconcile_orphaned_ssd_copies(db) -> int:
    """Corrige FileContentCopy SSD sem SsdCachePendingMove correspondente (órfãos).
    Retorna quantidade de registros corrigidos."""
    if not SSD_CACHE_ENABLED or not SSD_CACHE_DIR:
        return 0
    from database import FileContent, FileContentCopy, SsdCachePendingMove
    orphans = (
        db.query(FileContentCopy)
        .filter(FileContentCopy.volume_path == str(SSD_CACHE_DIR))
        .outerjoin(SsdCachePendingMove, SsdCachePendingMove.sha256 == FileContentCopy.sha256)
        .filter(SsdCachePendingMove.sha256.is_(None))
        .all()
    )
    fixed = 0
    for ssd_copy in orphans:
        sha256 = ssd_copy.sha256
        fallback = (
            db.query(FileContentCopy)
            .filter(FileContentCopy.sha256 == sha256,
                    FileContentCopy.volume_path != str(SSD_CACHE_DIR))
            .first()
        )
        fc = db.query(FileContent).filter(FileContent.sha256 == sha256).first()
        if fallback:
            if fc and fc.stored_at == ssd_copy.stored_at:
                fc.stored_at = fallback.stored_at
            db.delete(ssd_copy)
            db.commit()
            log.info(f"[ssd-cache] reconciliação: {sha256[:8]}… órfão SSD removido → {fallback.stored_at}")
            fixed += 1
        elif not Path(ssd_copy.stored_at).exists():
            db.delete(ssd_copy)
            db.commit()
            log.error(f"[ssd-cache] reconciliação: {sha256[:8]}… FileContentCopy SSD órfã removida (arquivo não existe)")
            fixed += 1
        elif _create_pending_move_for_ssd_copy(db, ssd_copy):
            # Arquivo só existe no SSD e não havia ninguém para movê-lo. Antes
            # isto era apenas um warning e o arquivo ficava no SSD até o próximo
            # reinício — recover_stuck_ssd_files, que conserta o mesmo estado, só
            # roda no startup.
            log.warning(f"[ssd-cache] reconciliação: {sha256[:8]}… arquivo no SSD sem cópia HDD "
                        f"e sem move pendente — pendência recriada")
            fixed += 1
        else:
            log.error(f"[ssd-cache] reconciliação: {sha256[:8]}… arquivo no SSD sem cópia HDD e sem move "
                      f"pendente — não foi possível recriar a pendência")
    return fixed


def _choose_ssd_move_dest(move, size: int) -> bool:
    """Reavalia o destino de um move SSD → HDD no momento da cópia.

    O destino gravado na pendência foi escolhido no upload, quando o arquivo
    caiu no SSD — às vezes horas antes. Nesse meio tempo, centenas de arquivos
    apontavam para o mesmo disco e o enchiam (ENOSPC). Mantém o destino se ele
    ainda comporta o arquivo; senão troca pelo melhor volume que comporte. Se
    nenhum couber, deixa como está e a tentativa segue o caminho de retry.

    Devolve False quando o destino está fora do ar (degraded/em migração) e não
    há alternativa: aí não há o que tentar — o caller pula a pendência sem
    contar retry, senão uma queda dos discos estacionava a fila inteira até o
    próximo reinício."""
    current = Path(move.dest_volume)
    threshold = STORAGE_FALLBACK_THRESHOLD_GB * 1024 ** 3
    usage = safe_disk_usage(current)
    if usage and usage.free - size > threshold and move.dest_volume not in EXCLUDED_VOLUMES:
        return True
    new_vol = pick_volume_for_size(size, exclude={move.dest_volume})
    if new_vol is None:
        if usage is None or move.dest_volume in EXCLUDED_VOLUMES:
            log.debug(f"[ssd-cache] {move.sha256[:8]}… destino {current.name} indisponível e "
                      f"nenhum outro volume disponível — aguardando")
            return False
        log.warning(f"[ssd-cache] {move.sha256[:8]}… nenhum volume com espaço para "
                    f"{fmt_bytes(size)} — mantendo destino {current.name}")
        return True
    move.dest_volume = str(new_vol)
    move.dest_path = str(content_path(move.sha256, new_vol))
    log.info(f"[ssd-cache] {move.sha256[:8]}… destino trocado {current.name} → {new_vol.name} "
             f"({fmt_bytes(size)}; {current.name} sem espaço ou fora do ar)")
    return True


def process_ssd_pending_moves(db) -> tuple[int, list[str]]:
    """Move up to 10 pending SSD-cached files to their HDD destination. Returns (count, sha256s) moved."""
    from database import SsdCachePendingMove, FileContent, FileContentCopy
    from sqlalchemy.exc import IntegrityError
    # Collect only sha256 keys upfront; commits inside the loop expire session objects,
    # so we re-query each row fresh to avoid "Instance has been deleted" errors.
    pending_sha256s = [m.sha256 for m in active_ssd_moves_query(db).limit(10).all()]
    completed = 0
    moved_sha256s: list[str] = []
    for sha256 in pending_sha256s:
        move = db.query(SsdCachePendingMove).filter(SsdCachePendingMove.sha256 == sha256).first()
        if move is None:
            continue  # processed by concurrent worker
        ssd_path = Path(move.ssd_path)
        ssd_path_str = move.ssd_path   # capturado antes: `move` expira em rollback
        if not ssd_path.exists():
            log.warning(f"[ssd-cache] {move.sha256[:8]}… arquivo ausente no SSD — removendo registro")
            db.delete(move)
            db.commit()
            continue
        size = ssd_path.stat().st_size
        if not _choose_ssd_move_dest(move, size):
            db.commit()
            continue
        db.commit()
        _redirected = False
        while True:
            dest_path = Path(move.dest_path)
            dest_volume = Path(move.dest_volume)
            try:
                fc = db.query(FileContent).filter(FileContent.sha256 == move.sha256).first()
                encrypted = bool(fc.encrypted) if fc else False
                expected = expected_stored_size(fc.size, encrypted) if fc else None
                # copy_verified grava num temporário e só renomeia depois de
                # conferir. Antes era cópia direta no caminho final: um ENOSPC no
                # meio deixava arquivo parcial lá — e o unlink de erro apagava uma
                # réplica que ensure_replicas podia já ter registrado nesse caminho
                # durante um dedup.
                try:
                    copy_verified(ssd_path, dest_path, move.sha256, encrypted, expected)
                except ReplicaSourceCorrupt as e:
                    move.retry_count += 1
                    log.warning(f"[ssd-cache] {move.sha256[:8]}… cópia no SSD não confere ({e}) — retry {move.retry_count}")
                    if move.retry_count >= MAX_SSD_MOVE_RETRIES:
                        _park_ssd_move(move, "cópia no SSD não confere (hash)")
                    db.commit()
                    break
                if fc:
                    fc.stored_at = str(dest_path)
                ssd_copy = (db.query(FileContentCopy)
                            .filter(FileContentCopy.sha256 == move.sha256,
                                    FileContentCopy.stored_at == move.ssd_path)
                            .first())
                if ssd_copy:
                    db.delete(ssd_copy)
                db.add(FileContentCopy(sha256=move.sha256, stored_at=str(dest_path), volume_path=str(dest_volume)))
                db.flush()
                ensure_replicas(move.sha256, dest_path, db)
                db.delete(move)
                db.commit()
                ssd_path.unlink(missing_ok=True)
                completed += 1
                moved_sha256s.append(sha256)
                log.info(f"[ssd-cache] {move.sha256[:8]}… movido SSD → {dest_path}")
                break
            except IntegrityError:
                db.rollback()
                # dest_path NÃO é removido aqui (era, antes): é o caminho
                # content-addressed do sha256 e o conteúdo acabou de ser conferido
                # por hash. Se o conflito veio de um worker concorrente que já
                # registrou essa mesma cópia, apagar o arquivo destruiria a única
                # cópia que o banco diz existir — mesmo motivo documentado em
                # _store_new_content. Só é apagado quando o próprio FileContent
                # sumiu (abaixo), aí não há registro para proteger.
                fc_exists = db.query(FileContent).filter(FileContent.sha256 == sha256).first()
                stale = db.query(SsdCachePendingMove).filter(SsdCachePendingMove.sha256 == sha256).first()
                if fc_exists is None:
                    # Orphan cleanup deletou o FileContent no meio do move.
                    if stale:
                        db.delete(stale)
                        db.commit()
                    dest_path.unlink(missing_ok=True)
                    ssd_path.unlink(missing_ok=True)
                    log.info(f"[ssd-cache] {sha256[:8]}… FileContent removido pelo orphan cleanup — move cancelado, arquivo SSD removido")
                    break
                if stale is None:
                    # Worker concorrente venceu e já removeu a pendência.
                    log.debug(f"[ssd-cache] {sha256[:8]}… já processado por worker concorrente — OK")
                    break
                # A pendência sobreviveu ao conflito. Se a cópia do destino já está
                # registrada, uma tentativa anterior gravou tudo menos a remoção da
                # linha de move (o commit do `finally` do worker persiste esse
                # meio-estado quando ensure_replicas levanta exceção). Sem
                # tratamento, toda tentativa seguinte batia na constraint e saía
                # por aqui sem contar retry — o arquivo ficava preso no SSD para
                # sempre e o monitor abria um job de move a cada 30s.
                hdd_copy = (db.query(FileContentCopy)
                            .filter(FileContentCopy.sha256 == sha256,
                                    FileContentCopy.stored_at == str(dest_path))
                            .first())
                if hdd_copy is None:
                    # Conflito em outra linha (réplica) — conta a tentativa para
                    # não retentar indefinidamente.
                    stale.retry_count += 1
                    log.warning(f"[ssd-cache] {sha256[:8]}… conflito de integridade sem cópia registrada "
                                f"no destino — retry {stale.retry_count}")
                    if stale.retry_count >= MAX_SSD_MOVE_RETRIES:
                        _park_ssd_move(stale, "conflito de integridade no destino")
                    db.commit()
                    break
                # Cópia do destino registrada e verificada: conclui a escrituração
                # em vez de copiar de novo. ensure_replicas não é chamado aqui de
                # propósito — foi justamente ele que provavelmente falhou na
                # tentativa anterior, e uma exceção dentro deste except abortaria
                # o lote inteiro; réplicas faltantes são responsabilidade do job
                # reconcile-replication.
                if fc_exists.stored_at == ssd_path_str:
                    fc_exists.stored_at = str(dest_path)
                ssd_copy = (db.query(FileContentCopy)
                            .filter(FileContentCopy.sha256 == sha256,
                                    FileContentCopy.stored_at == ssd_path_str)
                            .first())
                if ssd_copy:
                    db.delete(ssd_copy)
                db.delete(stale)
                db.commit()
                ssd_path.unlink(missing_ok=True)
                completed += 1
                moved_sha256s.append(sha256)
                log.info(f"[ssd-cache] {sha256[:8]}… move concluído — cópia no destino já registrada "
                         f"por tentativa anterior ({dest_path})")
                break
            except OSError as e:
                if e.errno == errno.ENOSPC and not _redirected:
                    new_vol = pick_volume_for_size(size, exclude={move.dest_volume})
                    if new_vol:
                        new_dest = content_path(sha256, new_vol)
                        old_vol_name = Path(move.dest_volume).name
                        move.dest_volume = str(new_vol)
                        move.dest_path = str(new_dest)
                        move.retry_count = 0
                        db.commit()
                        _redirected = True
                        log.warning(
                            f"[ssd-cache] {sha256[:8]}… disco cheio em {old_vol_name} "
                            f"— redirecionado para {new_vol.name}, retentando"
                        )
                        continue  # retry imediato com novo destino
                move.retry_count += 1
                log.warning(f"[ssd-cache] Erro ao mover {move.sha256[:8]}…: {e} — retry {move.retry_count}")
                if move.retry_count >= MAX_SSD_MOVE_RETRIES:
                    _park_ssd_move(move, f"erro de E/S ({e})")
                db.commit()
                break
    return completed, moved_sha256s

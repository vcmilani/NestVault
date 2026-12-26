"""
NestVault  v10.6.4
Cada execucao de backup cria uma nova versao dentro do label.
Conteudo identico e armazenado uma unica vez no servidor (deduplicacao por sha256).

Uso:
    nestvault backup ~/docs --label "docs" --server http://192.168.1.100:8000
    nestvault versions --label "docs" --server http://192.168.1.100:8000
    nestvault restore /tmp/r --label "docs" --version "2026-04-25T10:42:31"
    nestvault restore /tmp/r --label "docs" --version "2026-04-25T10:42:31" --exclude cache node_modules
    nestvault cleanup --label "docs" --keep 5
    nestvault backups --server http://192.168.1.100:8000

Changelog (cliente — histórico completo do sistema no README):
  v10.4 Exit code 1 quando backup/restore/cleanup terminam com erro (cron e
        systemd enxergam a falha); `cleanup --yes` para rodar sem terminal;
        restore grava num .nvpart e só troca o arquivo depois de conferir o
        sha256 (--overwrite não trunca mais o original antes do download) e
        restaura o mtime; Smart Skip marca a versão como failed se o /absorb
        falhar (antes ficava uma versão "done" vazia que virava baseline);
        symlinks de arquivo ignorados por padrão (--follow-symlinks) e
        --one-file-system; --exclude com curingas e caminhos relativos;
        labels e nomes de arquivo escapados na saída; retentativa em
        criar/fechar versão; um só prompt de chave em 401, e nenhum sem tty.
  v10.2 HTTP 507 (cota do usuário ou servidor sem espaço) aborta o backup com a
        mensagem do servidor em vez de retentar cinco vezes cada arquivo.
  v9.3  Restore entende caminhos gravados por clientes Windows (C:\\..., \\\\nas\\...)
        em qualquer SO — antes, no Windows, todo arquivo era recusado como
        "caminho inseguro"; a letra do drive vira pasta no destino e o
        --prefix casa por componente. delete/cleanup avisam quando o servidor
        (v9.3+) mandou os itens para a lixeira e até quando são restauráveis.
  v7.11 Pipeline de backup sobreposto (hash ∥ check ∥ upload) em vez de fases
        estanques; chunks de /check/batch em paralelo; Smart Skip — quando
        nada mudou desde a última versão "done" (e ela tem no máximo
        --full-rescan-days dias), o backup vira um único /absorb em vez de
        recomputar hash/check/register de cada arquivo; cache local de hash
        por label (~/.cache, ~/Library/Caches ou %LOCALAPPDATA% conforme o
        SO) evita refazer o GET /files completo quando nada mudou no
        servidor desde a última execução. Estratégias portadas do client
        macOS (NestVaultClient), que já usava um pipeline equivalente.
  v7.9  Backup por usuário (servidor v7.9+): a BACKUP_API_KEY passa a
        identificar uma conta (admin ou usuário comum) em vez de uma chave
        global — 403 ao tentar acessar um backup de outro usuário agora
        mostra "Acesso negado: <motivo>" em vez do erro HTTP genérico.
  v7.8  Registro em lote (/register/batch, servidor v7.8+): cache hits e
        conteúdo já existente registrados em lotes com um commit por request
        no servidor; conteúdo ausente escala para upload e falha do lote cai
        para o registro individual por arquivo.
  v7.7  Restore paralelo (--workers, padrao 4) com verificação SHA-256 por
        arquivo; walk de coleta ordena durante a varredura em vez de acumular
        a árvore inteira em memória; falha de /check/batch cai para upload
        direto sem inflar a contagem de erros.
  v7.0  Modo batch (/check/batch) com hashing em ProcessPoolExecutor e uploads
        paralelos; retry com backoff e gate global durante reenvio de upload;
        cache incremental por mtime+size da versão anterior.
  v5.1  Opção de reconectar conta cloud no dashboard (removida na v7.3 junto
        com o backend OAuth — cloud backup é via rclone desde então).
  v5.0  Prompt automático de API Key em erros 401 — ao receber autenticação
        negada, o cliente solicita a chave interativamente e retenta a
        operação sem necessidade de re-executar o comando.
  v4.8  Limpeza de versões por data (cleanup-by-date) com execução em background
        e lotes para evitar database is locked; operações de manutenção
        aparecem na tela de atividades da interface web.
  v4.6  Modo acumulativo (--accumulate): herda arquivos ausentes da versão
        anterior via absorb, ideal para galerias e acervos parciais.
  v4.5  Suporte a criptografia de arquivos existentes (encrypt-existing) e
        reconciliação de replicação (reconcile-replication).
"""

VERSION = "v10.6.4"

import os, re, sys, hashlib, argparse, base64, json, socket, threading, time
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import quote
from typing import Optional, Callable
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed

import requests
from rich.console import Console
from rich.table import Table, Column
from rich.panel import Panel
from rich.progress import (
    Progress, SpinnerColumn, BarColumn, MofNCompleteColumn,
    TextColumn, TimeRemainingColumn,
)
from rich import box
from rich.markup import escape

# -- Console & tema -----------------------------------------------------------
console = Console(highlight=False)
_verbose = False

AMBER = "#e8a940"
GREEN = "#4ecb8d"
RED   = "#e05c5c"
DIM   = "#5a6666"
TEXT  = "#c8d0ce"


def _header():
    console.print(f"\n  [bold {AMBER}]◈[/bold {AMBER}]  [bold {TEXT}]NESTVAULT[/bold {TEXT}]  [{DIM}]{VERSION}[/{DIM}]\n")


def _kv(key: str, val: str, val_style: str = TEXT):
    console.print(f"  [{DIM}]{key:<12}[/{DIM}]  [{val_style}]{escape(str(val))}[/{val_style}]")


def _info(msg: str):
    console.print(f"  [{TEXT}]{msg}[/{TEXT}]")


def _ok(msg: str):
    console.print(f"  [{GREEN}]{msg}[/{GREEN}]")


# _err/_warn/_dim recebem texto cru (caminhos, nomes de arquivo, mensagens de
# exceção) e o escapam: um nome como "x[/b].txt" derrubava o rich com MarkupError
# dentro do próprio handler de erro, e "[docs]" simplesmente sumia da saída.
def _err(msg: str):
    console.print(f"  [bold {RED}]✗[/bold {RED}]  [{RED}]{escape(msg)}[/{RED}]")


def _warn(msg: str):
    console.print(f"  [{AMBER}]⚠[/{AMBER}]  [{AMBER}]{escape(msg)}[/{AMBER}]")


def _dim(msg: str):
    if _verbose:
        console.print(f"  [{DIM}]{escape(msg)}[/{DIM}]")


def _make_progress() -> Progress:
    return Progress(
        SpinnerColumn(style=AMBER),
        TextColumn(f"[{TEXT}]{{task.description}}"),
        BarColumn(style=DIM, complete_style=AMBER, finished_style=GREEN),
        MofNCompleteColumn(table_column=Column(style=TEXT)),
        TimeRemainingColumn(table_column=Column(style=DIM)),
        console=console,
        transient=False,
    )


def _scan_progress() -> Progress:
    """Linha viva (spinner + texto) para etapas sem total conhecido."""
    return Progress(
        SpinnerColumn(style=AMBER),
        TextColumn(f"[{TEXT}]{{task.description}}"),
        console=console,
        transient=True,
    )


def _short_path(path: str, width: int = 50) -> str:
    return path if len(path) <= width else "…" + path[-(width - 1):]


# -- Config -------------------------------------------------------------------
DEFAULT_SERVER = "http://localhost:8000"


def _load_api_key() -> str:
    key = os.getenv("BACKUP_API_KEY", "")
    try:
        key.encode("latin-1")
    except UnicodeEncodeError:
        _err(
            "BACKUP_API_KEY contem caracteres invalidos (ex: aspas curvas).\n"
            "      Copie a chave novamente usando apenas caracteres ASCII simples."
        )
        sys.exit(1)
    return key


API_KEY = _load_api_key()
IGNORED_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


_prompt_lock = threading.Lock()


def _prompt_api_key(rejected: Optional[str] = None) -> bool:
    """Pede a chave no terminal após um 401. True se a chave mudou.

    Um só prompt por chave rejeitada: com --workers 8 cada thread abria o seu
    getpass por cima dos outros. Sem terminal (cron), não há o que perguntar —
    antes o getpass levantava EOFError dentro do worker."""
    global API_KEY
    with _prompt_lock:
        if rejected is not None and API_KEY != rejected:
            return True  # outra thread já trocou a chave
        if not sys.stdin.isatty():
            _err("Autenticação negada (401) e sem terminal para pedir a chave — defina BACKUP_API_KEY.")
            return False
        import getpass
        _warn("Autenticação necessária — informe a API Key.")
        try:
            key = getpass.getpass("  API Key: ").strip()
        except (EOFError, KeyboardInterrupt):
            return False
        if key and key != API_KEY:
            API_KEY = key
            return True
        return False


CHUNK_SIZE = 1024 * 1024  # 1 MB


def _q(part: str) -> str:
    """Segmento de URL: um label com '#', '?', '%' ou '/' truncava a URL ou caía
    em outra rota."""
    return quote(str(part), safe="")


# -- Helpers ------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        while chunk := f.read(CHUNK_SIZE):
            h.update(chunk)
    return h.hexdigest()


def _hash_item(item: tuple) -> tuple:
    fp, op, mtime, size = item
    try:
        return op, sha256_file(fp), size, mtime
    except OSError:
        return op, None, size, mtime


def build_headers(extra: Optional[dict] = None) -> dict:
    h = {"X-API-Key": API_KEY}
    if extra:
        h.update(extra)
    return h


def encode_path(path: str) -> str:
    return base64.b64encode(path.encode("utf-8")).decode("ascii")


def fmt_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def now_key() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S")


# -- HTTP session -------------------------------------------------------------
class _AuthSession(requests.Session):
    def request(self, method, url, **kwargs):
        r = super().request(method, url, **kwargs)
        if r.status_code == 401:
            rejected = (kwargs.get('headers') or {}).get('X-API-Key')
            if not _prompt_api_key(rejected):
                return r  # sem chave nova: o caller vê o 401 e conta o erro
            if 'headers' in kwargs and API_KEY:
                kwargs['headers']['X-API-Key'] = API_KEY
            data = kwargs.get('data')
            if data is not None and hasattr(data, 'seek'):
                # O corpo (ex: _ProgressReader de upload_file) já foi consumido pela
                # tentativa anterior — sem rebobinar, a retentativa reenviava um body
                # vazio/truncado e o servidor gravava o arquivo incompleto.
                try:
                    data.seek(0)
                except (OSError, ValueError):
                    pass
            r = super().request(method, url, **kwargs)
        if r.status_code == 403:
            # Chave valida mas sem posse deste backup — retentar nao ajuda
            # (diferente de 401/5xx/429), entao falha com mensagem clara em
            # vez do "403 Client Error: Forbidden" generico do raise_for_status.
            try:
                detail = r.json().get("detail", "Sem permissao sobre este backup")
            except Exception:
                detail = "Sem permissao sobre este backup"
            raise requests.HTTPError(f"Acesso negado: {detail}", response=r)
        if r.status_code == 507:
            # Cota do usuário (ou disco do servidor) cheia — retentar não ajuda.
            try:
                detail = r.json().get("detail", "Sem espaco no servidor")
            except Exception:
                detail = "Sem espaco no servidor"
            raise requests.HTTPError(f"Sem espaco: {detail}", response=r)
        return r


_session = _AuthSession()
_session.headers.update({"Connection": "keep-alive"})
# Pool dimensionado para --workers > 10 (default do requests é 10, que descarta
# e reabre conexões sob concorrência alta)
_adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=32)
_session.mount("http://", _adapter)
_session.mount("https://", _adapter)

_RETRY_ATTEMPTS = 3
UPLOAD_RETRY_DELAYS = [5, 10, 20, 40, 80]  # segundos entre tentativas de upload


def _with_retries(fn: Callable, what: str):
    """Executa fn com backoff exponencial (1s, 2s) para erros transientes:
    conexão/timeout e HTTP 429/5xx. Seguro para uploads — o servidor deduplica
    por sha256 e o registro de versão é upsert, então retentar não duplica nada."""
    for attempt in range(1, _RETRY_ATTEMPTS + 1):
        try:
            return fn()
        except requests.RequestException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            transient = status is None or status == 429 or (status >= 500 and status != 507)
            if not transient or attempt == _RETRY_ATTEMPTS:
                raise
            delay = 2 ** (attempt - 1)
            _warn(f"{what}: {e} — retentando em {delay}s ({attempt}/{_RETRY_ATTEMPTS - 1})")
            time.sleep(delay)


def _upload_with_backoff(
    fn: Callable,
    what: str,
    retry_gate: threading.Event,
    abort_event: threading.Event,
):
    """Tenta fn() com até 5 retentativas (delays: 5s, 10s, 20s, 40s, 80s).
    Enquanto retenta, limpa retry_gate para bloquear outros workers de upload.
    Se todas as tentativas falharem, sinaliza abort_event e levanta a exceção."""
    if abort_event.is_set():
        return
    retry_gate.wait()
    if abort_event.is_set():
        return

    try:
        fn()
        return
    except requests.RequestException as first_err:
        if getattr(getattr(first_err, "response", None), "status_code", None) == 507:
            # Cota/espaço esgotado: os outros arquivos também seriam recusados.
            _err(f"{what}: {first_err} — abortando backup")
            abort_event.set()
            raise
        retry_gate.clear()
        _warn(f"{what}: erro no envio — bloqueando outros uploads e retentando...")
        last_err = first_err

    try:
        for i, delay in enumerate(UPLOAD_RETRY_DELAYS, 1):
            if abort_event.is_set():
                raise last_err
            _warn(f"  [{i}/{len(UPLOAD_RETRY_DELAYS)}] aguardando {delay}s...")
            time.sleep(delay)
            if abort_event.is_set():
                raise last_err
            try:
                fn()
                _ok(f"{what}: enviado com sucesso na tentativa {i + 1}")
                return
            except requests.RequestException as e:
                last_err = e
                _warn(f"  Tentativa {i} falhou: {e}")

        _err(f"{what}: falhou após {len(UPLOAD_RETRY_DELAYS)} tentativas — abortando backup")
        abort_event.set()
        raise last_err
    finally:
        retry_gate.set()


# -- API calls ----------------------------------------------------------------
def ensure_backup(server, label, client_name, prefix):
    r = _session.post(f"{server}/backups",
                      json={"label": label, "client_name": client_name, "prefix": prefix},
                      headers=build_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def create_version(server, label, version_key):
    r = _session.post(f"{server}/backups/{_q(label)}/versions",
                      json={"version_key": version_key},
                      headers=build_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def finish_version(server, label, version_key, status="done"):
    r = _session.patch(f"{server}/backups/{_q(label)}/versions/{_q(version_key)}",
                       json={"status": status},
                       headers=build_headers(), timeout=10)
    r.raise_for_status()


def check_file(server, label, version_key, original_path, sha256, size, mtime):
    r = _session.post(f"{server}/check",
                      json={"backup_label": label, "version_key": version_key,
                            "original_path": original_path,
                            "sha256": sha256, "size": size, "mtime": mtime},
                      headers=build_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def register_file(server, label, version_key, original_path, mtime, sha256):
    r = _session.post(
        f"{server}/upload",
        headers=build_headers({
            "X-Backup-Label":   label,
            "X-Version-Key":    version_key,
            "X-Original-Path":  encode_path(original_path),
            "X-Mtime":          str(mtime),
            "X-Content-Sha256": sha256,
        }),
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


class _ProgressReader:
    def __init__(self, path: Path, advance: Callable[[int], None]):
        self._f = open(path, "rb", buffering=0)
        self._advance = advance

    def read(self, size: int = -1) -> bytes:
        chunk = self._f.read(size)
        if chunk:
            self._advance(len(chunk))
        return chunk

    def seek(self, offset: int, whence: int = 0) -> int:
        # Permite ao retry de 401 (_AuthSession.request) reenviar o arquivo do início
        # — sem isso, um upload cujo body já tinha sido parcial/totalmente consumido
        # (o reader chegou perto do EOF) reenviava um body vazio ou truncado na
        # retentativa, e o servidor gravava um arquivo incompleto sob o sha256 certo.
        return self._f.seek(offset, whence)

    def close(self):
        self._f.close()


def upload_file(server, local_path: Path, label, version_key, original_path, mtime,
                progress: Optional[Progress] = None):
    file_size = local_path.stat().st_size
    # Escala com o tamanho: 1s por MB, mínimo 300s para hardware lento ou replicação
    read_timeout = max(300, file_size // (1024 * 1024))

    task_id = None
    if progress and file_size > 0:
        task_id = progress.add_task(
            local_path.name[:40],
            total=file_size / (1024 * 1024),
        )

    def _advance(n: int):
        if progress and task_id is not None:
            progress.update(task_id, advance=n / (1024 * 1024))

    reader = _ProgressReader(local_path, _advance)
    try:
        r = _session.post(
            f"{server}/upload",
            data=reader,
            headers=build_headers({
                "X-Backup-Label":  label,
                "X-Version-Key":   version_key,
                "X-Original-Path": encode_path(original_path),
                "X-Mtime":         str(mtime),
                "Content-Type":    "application/octet-stream",
                "Content-Length":  str(file_size),
            }),
            timeout=(10, read_timeout),
        )
    finally:
        if progress and task_id is not None:
            progress.remove_task(task_id)
        reader.close()
    r.raise_for_status()
    return r.json()


def check_batch(server, label, version_key, items: list[dict]) -> list[dict]:
    r = _session.post(
        f"{server}/check/batch",
        json={"backup_label": label, "version_key": version_key, "files": items},
        headers=build_headers(),
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def register_batch(server, label, version_key, items: list[dict]) -> dict:
    """Registra em lote conteúdo já existente no storage (servidor v7.8+).
    Itens: {original_path, sha256, mtime}. Um único commit por lote no servidor,
    em vez de um request + commit por arquivo."""
    r = _session.post(
        f"{server}/register/batch",
        json={"backup_label": label, "version_key": version_key, "files": items},
        headers=build_headers(),
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def absorb_version(server: str, label: str, version_key: str, source_version_key: str) -> dict:
    r = _session.post(
        f"{server}/backups/{_q(label)}/versions/{_q(version_key)}/absorb",
        json={"source_version_key": source_version_key},
        headers=build_headers(),
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def _server_version(server: str) -> tuple[int, int]:
    """(major, minor) reportados pelo /health — (0, 0) se indisponível.
    Uma única chamada alimenta todos os gates de feature (batch check >= 2.6,
    batch register >= 7.8)."""
    last = None
    for attempt in range(2):
        try:
            r = _session.get(f"{server}/health", headers=build_headers(), timeout=5)
            if r.ok:
                parts = r.json().get("version", "0.0.0").split(".")
                return (int(parts[0]), int(parts[1]))
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = str(e)
        if attempt == 0:
            time.sleep(1)
    # Antes caía em silêncio no modo lento (check por arquivo, sem lote) — uma
    # falha passageira do /health custava um backup inteiro sem batch.
    _warn(f"/health indisponível ({last}) — seguindo no modo compatível, sem lote")
    return (0, 0)


def _fmt_purge_after(iso: Optional[str]) -> str:
    """Data de expiração da lixeira (servidor 9.3+) no formato dd/mm/aaaa."""
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return "o fim do prazo da lixeira"


def delete_label_api(server, label):
    r = _session.delete(f"{server}/backups/{_q(label)}", headers=build_headers(), timeout=30)
    r.raise_for_status()
    return r.json()


def force_cleanup_orphans_api(server):
    r = _session.post(f"{server}/maintenance/cleanup-orphans", headers=build_headers(), timeout=60)
    r.raise_for_status()
    return r.json()


def force_rereplicate_api(server):
    r = _session.post(f"{server}/maintenance/rereplicate", headers=build_headers(), timeout=(10, None))
    r.raise_for_status()
    return r.json()

def force_reconcile_api(server):
    r = _session.post(f"{server}/maintenance/reconcile-replication", headers=build_headers(), timeout=(10, None))
    r.raise_for_status()
    return r.json()


def force_encrypt_existing_api(server):
    r = _session.post(f"{server}/maintenance/encrypt-existing", headers=build_headers(), timeout=(10, None))
    r.raise_for_status()
    return r.json()


def sync_version(server, label, version_key, existing_paths):
    r = _session.post(f"{server}/sync",
                      json={"backup_label": label, "version_key": version_key,
                            "existing_paths": existing_paths},
                      headers=build_headers(), timeout=30)
    r.raise_for_status()
    return r.json()


# -- Cache local de hash -------------------------------------------------------
# Espelha localmente o indice da ultima versao 'done' de um label para evitar
# o GET /files completo (+ parse do JSON inteiro) em toda execucao. So e usado
# como substituto quando o version_key bate exatamente com o ultimo 'done' do
# servidor — nunca como fonte de verdade nao verificada, entao um cache miss
# (ou corrompido) so custa cair de volta no fetch completo de sempre.
def _local_cache_dir() -> Path:
    """Diretorio base de cache seguindo a convencao de cada SO:
    macOS -> ~/Library/Caches ; Windows -> %LOCALAPPDATA% ; Linux -> XDG
    ($XDG_CACHE_HOME ou ~/.cache)."""
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "nestvault"


def _local_cache_path(label: str) -> Path:
    # Sufixo com hash do label: "a/b" e "a_b" viravam o mesmo arquivo.
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label)
    return _local_cache_dir() / f"{safe}-{hashlib.sha1(label.encode()).hexdigest()[:8]}.json"


def _load_local_hash_cache(label: str) -> dict:
    try:
        with open(_local_cache_path(label), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("files"), dict) and data.get("version_key"):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_local_hash_cache(label: str, version_key: str, files: dict):
    if not files:
        return
    path = _local_cache_path(label)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version_key": version_key, "files": files}, f)
        tmp.replace(path)
    except OSError:
        pass  # cache local eh so uma otimizacao; falha aqui nao pode quebrar o backup


def _fetch_prev_cache(server, label) -> tuple[Optional[str], dict]:
    try:
        r = _session.get(f"{server}/backups/{_q(label)}/versions",
                         headers=build_headers(), timeout=10)
        if not r.ok:
            return None, {}
        # Uma versão done SEM arquivos não serve de baseline: era o que um absorb
        # falho deixava para trás, e o run seguinte herdava do vazio.
        last_done = next((v for v in r.json()
                          if v["status"] == "done" and v.get("file_count", 1) > 0), None)
        if not last_done:
            return None, {}
        version_key = last_done["version_key"]

        local = _load_local_hash_cache(label)
        if local.get("version_key") == version_key:
            return version_key, local["files"]

        r2 = _session.get(
            f"{server}/files",
            headers=build_headers(),
            params={"backup_label": label, "version_key": version_key},
            timeout=30,
        )
        if not r2.ok:
            return None, {}
        return version_key, {f["original_path"]: f for f in r2.json()}
    except requests.RequestException:
        return None, {}


# -- Smart Skip ------------------------------------------------------------
def _version_age_days(version_key: str) -> float:
    """Idade aproximada (em dias) de uma versao a partir do seu version_key
    (gerado por now_key(), formato %Y-%m-%dT%H:%M:%S). Retorna infinito se
    nao for possivel parsear, forcando o caminho seguro (sem smart skip)."""
    try:
        dt = datetime.strptime(version_key, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return float("inf")
    return (datetime.now() - dt).total_seconds() / 86400


def _smart_skip_eligible(
    pending_hash: list, current_paths: set, prev_paths: set,
    prev_done_key: Optional[str], accumulate: bool, full_rescan_days: float,
) -> bool:
    """Verdadeiro quando nada mudou desde a ultima versao 'done' (sem
    arquivos novos/modificados, sem delecoes) e ela nao esta velha demais —
    nesse caso o backup vira um /absorb unico em vez de recomputar
    hash/check/register de cada arquivo (mesma ideia do Smart Skip do client
    macOS)."""
    if accumulate or prev_done_key is None or pending_hash:
        return False
    if current_paths != prev_paths:
        return False
    return _version_age_days(prev_done_key) <= full_rescan_days


# -- Backup -------------------------------------------------------------------
def _excluded(name: str, rel: str, patterns: list) -> bool:
    """--exclude casa pelo nome (`*.tmp`, `node_modules`) ou pelo caminho relativo
    à raiz (`docs/cache`, `*/build`). Antes só o nome exato."""
    return any(fnmatch(name, p) or fnmatch(rel, p) for p in patterns)


def _absorb_ok(absorb_result: Optional[dict], smart_skip_used: bool, prev_cache: dict) -> bool:
    """O absorb cumpriu o papel? Falhou → não. No smart skip, herdar zero
    arquivos de uma versão anterior que tinha arquivos também é falha: a versão
    ficaria "done" e vazia, o próximo run herdaria dela, e o `cleanup --keep N`
    acabaria apagando todas as versões reais."""
    if absorb_result is None:
        return False
    if smart_skip_used and prev_cache and absorb_result.get("inherited", 0) == 0:
        return False
    return True


def _chunked(lst: list, n: int):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def backup_directory(
    directory, label, server=DEFAULT_SERVER, dry_run=False,
    path_prefix=None, exclude=None, client_name=None, workers=4, verbose=False,
    batch_size=100, hash_workers=None, accumulate=False, full_rescan_days=7.0,
    follow_symlinks=False, one_file_system=False,
):
    global _verbose
    _verbose = verbose

    root = Path(directory).resolve()
    if not root.exists():
        _err(f"Diretorio nao encontrado: {root}")
        sys.exit(1)

    client_name = client_name or socket.gethostname()
    version_key = now_key()

    if not dry_run:
        # Com retentativa: um soluço de rede aqui abortava com traceback.
        _with_retries(lambda: ensure_backup(server, label, client_name, path_prefix), "backups")
        _with_retries(lambda: create_version(server, label, version_key), "versao")

    _kv("Label", label, AMBER)
    _kv("Versao", version_key)
    if dry_run:
        _kv("Modo", "dry-run", AMBER)

    if dry_run:
        prev_done_key, prev_cache = None, {}
    else:
        with console.status(f"[{TEXT}]Buscando cache da versao anterior…", spinner_style=AMBER):
            prev_done_key, prev_cache = _fetch_prev_cache(server, label)
    if prev_cache:
        _dim(f"Cache: {len(prev_cache)} arquivo(s) da versao anterior")

    # Ordena dirs/arquivos durante o walk (determinístico) em vez de acumular
    # a árvore inteira numa lista extra e ordenar globalmente no final.
    pending = []
    n_dirs = 0
    n_symlinks = 0
    n_other_fs = 0
    patterns = list(exclude or [])
    root_dev = root.stat().st_dev if one_file_system else None
    with _scan_progress() as scan_progress:
        scan_task = scan_progress.add_task("Varrendo…", total=None)
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: _dim(f"Aviso: {e}")):
            n_dirs += 1
            rel_dir = os.path.relpath(dirpath, root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            current = escape(_short_path(rel_dir or "."))

            def _show_scan():
                scan_progress.update(
                    scan_task,
                    description=(
                        f"Varrendo  {len(pending)} arquivos · {n_dirs} pastas  "
                        f"[{DIM}]{current}[/{DIM}]"
                    ),
                )

            _show_scan()
            # Poda in-place: pastas do --exclude (e tudo abaixo delas) nem são
            # lidas, em vez de percorridas inteiras e filtradas arquivo a arquivo.
            # Com --one-file-system, pontos de montagem (volume externo, share de
            # rede, ~/Library/CloudStorage) também ficam de fora.
            kept = []
            for d in sorted(dirnames):
                rel_d = f"{rel_dir}/{d}" if rel_dir else d
                if _excluded(d, rel_d, patterns):
                    continue
                if root_dev is not None:
                    try:
                        if os.lstat(os.path.join(dirpath, d)).st_dev != root_dev:
                            n_other_fs += 1
                            continue
                    except OSError:
                        continue
                kept.append(d)
            dirnames[:] = kept
            for i, name in enumerate(sorted(filenames), 1):
                if i % 1000 == 0:
                    _show_scan()
                rel_f = f"{rel_dir}/{name}" if rel_dir else name
                if name in IGNORED_NAMES or _excluded(name, rel_f, patterns):
                    continue
                fp = Path(dirpath) / name
                # Symlink de arquivo: is_file() o seguia, e um link para fora da
                # raiz (~/.ssh/id_rsa, /etc/...) subia como conteúdo do backup.
                if fp.is_symlink() and not follow_symlinks:
                    n_symlinks += 1
                    continue
                if not fp.is_file():
                    continue
                op = str(fp) if not path_prefix else str(Path(path_prefix) / fp.relative_to(root))
                pending.append((fp, op))

    total = len(pending)
    _kv("Arquivos", str(total))
    if n_symlinks:
        _dim(f"{n_symlinks} symlink(s) ignorado(s) (use --follow-symlinks para incluir)")
    if n_other_fs:
        _dim(f"{n_other_fs} ponto(s) de montagem ignorado(s) (--one-file-system)")

    stats = {"uploaded": 0, "registered": 0, "fast": 0, "skipped": 0, "errors": 0}
    lock         = threading.Lock()
    _retry_gate  = threading.Event()
    _retry_gate.set()
    _abort_event = threading.Event()
    all_paths = [op for _, op in pending]

    server_ver = (0, 0) if dry_run else _server_version(server)
    use_batch          = server_ver >= (2, 6)
    use_batch_register = server_ver >= (7, 8)
    effective = 1 if dry_run else workers
    effective_hash = 1 if dry_run else (hash_workers or os.cpu_count() or 4)
    smart_skip_used = False
    files_snapshot: dict[str, dict] = {}

    if use_batch:
        _dim(f"Modo batch {batch_size} arq/req  ·  {effective} threads upload  ·  {effective_hash} proc hash")
    if use_batch_register:
        _dim("Registro em lote (/register/batch, servidor v7.8+)")

    console.print()

    with _make_progress() as progress:
        overall = progress.add_task("Aguardando", total=total)

        def _update_bar():
            with lock:
                desc = (
                    f"[{AMBER}]↑ {stats['uploaded']}[/{AMBER}]  "
                    f"[{GREEN}]⊕ {stats['registered']}[/{GREEN}]  "
                    f"[{DIM}]⚡ {stats['fast']}  ✗ {stats['errors']}[/{DIM}]"
                )
            progress.update(overall, advance=1, description=desc)

        if use_batch:
            # ----- split cache-hit vs. precisa-hash (necessario de qualquer
            # forma para detectar arquivos deletados) -----
            fast_files   = []
            pending_hash = []
            vanished     = False  # arquivo sumiu entre o walk e o stat — desabilita smart skip

            compare = progress.add_task(f"[{DIM}]Comparando com cache[/{DIM}]", total=total)
            for fp, op in pending:
                progress.update(compare, advance=1)
                try:
                    stat = fp.stat()
                except OSError:
                    _warn(f"Arquivo desapareceu antes do backup — ignorado: {op}")
                    stats["skipped"] += 1
                    vanished = True
                    _update_bar()
                    continue
                size   = stat.st_size
                mtime  = stat.st_mtime
                cached = prev_cache.get(op)
                if cached and cached["mtime"] == mtime and cached["size"] == size:
                    fast_files.append((fp, op, mtime, cached["sha256"], cached["size"]))
                else:
                    pending_hash.append((fp, op, mtime, size))
            progress.remove_task(compare)

            smart_skip_used = not vanished and _smart_skip_eligible(
                pending_hash, set(all_paths), set(prev_cache.keys()),
                prev_done_key, accumulate, full_rescan_days,
            )

            if smart_skip_used:
                _info(f"Nada mudou desde {prev_done_key} — herdando via absorb (smart skip)")
                files_snapshot.update(prev_cache)
                stats["fast"] = total
                progress.update(overall, completed=total,
                                description=f"[{GREEN}]smart skip — nada mudou[/{GREEN}]")
            else:
                # ----- pipeline: hashing (produtor) sobreposto a check/upload
                # (consumidores), em vez de fases estanques -----
                fp_map = {op: fp for fp, op, *_ in pending_hash}

                def _record_success(op, sha256, size, mtime, kind):
                    with lock:
                        stats[kind] += 1
                        files_snapshot[op] = {"original_path": op, "sha256": sha256,
                                               "size": size, "mtime": mtime}

                def _do_fast(fp, op, mtime, sha256, size):
                    if _abort_event.is_set():
                        return
                    try:
                        _dim(f"FAST  {op}")
                        _with_retries(lambda: register_file(server, label, version_key, op, mtime, sha256), op)
                        _record_success(op, sha256, size, mtime, "fast")
                    except requests.RequestException as e:
                        _err(f"{op}: {e}")
                        with lock:
                            stats["errors"] += 1
                    finally:
                        _update_bar()

                def _do_action(op, action, sha256, size, mtime, fp):
                    if _abort_event.is_set():
                        return
                    try:
                        if action == "skip":
                            _dim(f"SKIP  {op}")
                            _record_success(op, sha256, size, mtime, "skipped")
                        elif action == "register":
                            _dim(f"REG   {op}  ({fmt_size(size)})")
                            _with_retries(lambda: register_file(server, label, version_key, op, mtime, sha256), op)
                            _record_success(op, sha256, size, mtime, "registered")
                        else:
                            _dim(f"UP    {op}  ({fmt_size(size)})")
                            _upload_with_backoff(
                                lambda: upload_file(server, fp, label, version_key, op, mtime, progress),
                                op, _retry_gate, _abort_event,
                            )
                            if not _abort_event.is_set():
                                _record_success(op, sha256, size, mtime, "uploaded")
                    except requests.RequestException as e:
                        _err(f"{op}: {e}")
                        with lock:
                            stats["errors"] += 1
                    finally:
                        _update_bar()

                def _do_register_batch(chunk):
                    """Registra um lote (conteúdo já no storage) em uma request.
                    Conteúdo ausente no servidor escala para upload; falha do lote
                    inteiro cai para o registro individual por arquivo."""
                    if _abort_event.is_set():
                        return
                    items = [{"original_path": op, "sha256": sha256, "mtime": mtime}
                             for _fp, op, mtime, sha256, _size, _kind in chunk]
                    try:
                        resp = _with_retries(
                            lambda: register_batch(server, label, version_key, items),
                            f"register/batch ({len(items)} arq)")
                    except requests.RequestException as e:
                        _warn(f"Register em lote falhou ({len(chunk)} arquivo(s) → registro individual): {e}")
                        for _fp, op, mtime, sha256, size, kind in chunk:
                            if _abort_event.is_set():
                                return
                            try:
                                _with_retries(lambda: register_file(server, label, version_key, op, mtime, sha256), op)
                                _record_success(op, sha256, size, mtime, kind)
                            except requests.RequestException as e2:
                                _err(f"{op}: {e2}")
                                with lock:
                                    stats["errors"] += 1
                            finally:
                                _update_bar()
                        return

                    # Resultados são posicionais (o servidor responde na ordem do request)
                    for (fp, op, mtime, sha256, size, kind), result in zip(chunk, resp["results"]):
                        if _abort_event.is_set():
                            return
                        try:
                            if result.get("registered"):
                                _dim(f"BREG  {op}")
                                _record_success(op, sha256, size, mtime, kind)
                            else:
                                # Conteúdo sumiu do storage — escala para upload completo
                                _dim(f"UP    {op}  (conteudo ausente no servidor)")
                                _upload_with_backoff(
                                    lambda: upload_file(server, fp, label, version_key, op, mtime, progress),
                                    op, _retry_gate, _abort_event,
                                )
                                if not _abort_event.is_set():
                                    _record_success(op, sha256, size, mtime, "uploaded")
                        except requests.RequestException as e:
                            _err(f"{op}: {e}")
                            with lock:
                                stats["errors"] += 1
                        finally:
                            _update_bar()

                def _check_and_dispatch(items, net_pool):
                    """Roda no pool de check: faz o /check/batch de um chunk e
                    despacha (sem bloquear) o register/upload resultante no
                    net_pool — retorna os futures para o chamador aguardar
                    depois, permitindo que o proximo chunk ja seja hasheado
                    e checado enquanto este ainda esta sendo enviado."""
                    if _abort_event.is_set():
                        return []
                    try:
                        results = check_batch(server, label, version_key, items)
                    except requests.RequestException as e:
                        # Falha do lote não é falha dos arquivos: cai para upload
                        # direto (o /upload deduplica no servidor) sem inflar a
                        # contagem de erros — um aviso único por lote basta.
                        _warn(f"Batch check falhou ({len(items)} arquivo(s) → upload direto): {e}")
                        return [
                            net_pool.submit(_do_action, item["original_path"], "upload",
                                            item["sha256"], item["size"], item["mtime"],
                                            fp_map[item["original_path"]])
                            for item in items
                        ]

                    futs = []
                    register_chunk = []
                    for item, result in zip(items, results):
                        op, sha256 = item["original_path"], item["sha256"]
                        size, mtime = item["size"], item["mtime"]
                        fp = fp_map[op]
                        if not result["needs_upload"]:
                            action = "skip"
                        elif result.get("content_exists"):
                            action = "register"
                        else:
                            action = "upload"
                        if use_batch_register and action == "register":
                            register_chunk.append((fp, op, mtime, sha256, size, "registered"))
                        else:
                            futs.append(net_pool.submit(_do_action, op, action, sha256, size, mtime, fp))
                    for sub in _chunked(register_chunk, batch_size):
                        futs.append(net_pool.submit(_do_register_batch, sub))
                    return futs

                with ThreadPoolExecutor(max_workers=effective) as net_pool, \
                     ThreadPoolExecutor(max_workers=min(4, effective)) as check_pool, \
                     ProcessPoolExecutor(max_workers=effective_hash) as hash_pool:

                    dispatch_futures = []

                    # Cache hits não dependem de hashing: disparam na hora,
                    # em paralelo com o hashing dos arquivos novos/modificados.
                    if use_batch_register:
                        register_work = [(fp, op, mtime, sha256, size, "fast")
                                         for fp, op, mtime, sha256, size in fast_files]
                        for chunk in _chunked(register_work, batch_size):
                            dispatch_futures.append(net_pool.submit(_do_register_batch, chunk))
                    else:
                        for fp, op, mtime, sha256, size in fast_files:
                            dispatch_futures.append(net_pool.submit(_do_fast, fp, op, mtime, sha256, size))

                    # Hashing é o produtor: consome os resultados conforme
                    # terminam (não espera a lista inteira) e vai enchendo um
                    # buffer que dispara o check assim que atinge batch_size,
                    # sem esperar o restante do hashing.
                    hash_futures = {hash_pool.submit(_hash_item, item): item for item in pending_hash}
                    check_futures = []
                    buffer = []
                    for hf in as_completed(hash_futures):
                        try:
                            op, sha256, size, mtime = hf.result()
                        except Exception as exc:  # noqa: BLE001 — BrokenProcessPool etc.
                            _err(f"Hash falhou ({hash_futures[hf][1]}): {exc}")
                            with lock:
                                stats["errors"] += 1
                            _update_bar()
                            continue
                        if sha256 is None:
                            _warn(f"Arquivo desapareceu durante hashing — ignorado: {op}")
                            with lock:
                                stats["skipped"] += 1
                            _update_bar()
                            continue
                        buffer.append({"original_path": op, "sha256": sha256, "size": size, "mtime": mtime})
                        if len(buffer) >= batch_size:
                            check_futures.append(check_pool.submit(_check_and_dispatch, buffer, net_pool))
                            buffer = []
                    if buffer:
                        check_futures.append(check_pool.submit(_check_and_dispatch, buffer, net_pool))

                    # Cada check_future retorna (sem bloquear) a lista de
                    # register/upload que ele já disparou no net_pool — esse
                    # trabalho já começou a rodar em paralelo enquanto os
                    # próximos chunks ainda estavam sendo hasheados/checados.
                    for cf in as_completed(check_futures):
                        if exc := cf.exception():
                            _err(f"Erro inesperado no check: {exc}")
                            with lock:
                                stats["errors"] += 1
                        else:
                            dispatch_futures.extend(cf.result())

                    for fut in as_completed(dispatch_futures):
                        if exc := fut.exception():
                            _err(f"Erro inesperado: {exc}")
                            with lock:
                                stats["errors"] += 1

        else:
            # ----- Fallback: check individual por worker -----
            def process(fp: Path, op: str):
                if _abort_event.is_set():
                    return
                try:
                    stat  = fp.stat()
                    size  = stat.st_size
                    mtime = stat.st_mtime
                    cached = prev_cache.get(op)
                    if cached and cached["mtime"] == mtime and cached["size"] == size:
                        _dim(f"FAST  {op}  ({fmt_size(size)})")
                        if not dry_run:
                            _with_retries(lambda: register_file(server, label, version_key, op, mtime, cached["sha256"]), op)
                        with lock:
                            stats["fast"] += 1
                        return

                    sha256 = sha256_file(fp)
                    if dry_run:
                        # A versão não existe no servidor: /check devolveria 404.
                        _dim(f"UP    {op}  ({fmt_size(size)})  [dry-run]")
                        with lock:
                            stats["uploaded"] += 1
                        return
                    check  = _with_retries(lambda: check_file(server, label, version_key, op, sha256, size, mtime), op)

                    if not check["needs_upload"]:
                        _dim(f"SKIP  {op}")
                        with lock:
                            stats["skipped"] += 1
                    elif check.get("content_exists"):
                        _dim(f"REG   {op}  ({fmt_size(size)})")
                        if not dry_run:
                            _with_retries(lambda: register_file(server, label, version_key, op, mtime, sha256), op)
                        with lock:
                            stats["registered"] += 1
                    else:
                        _dim(f"UP    {op}  ({fmt_size(size)})")
                        if not dry_run:
                            _upload_with_backoff(
                                lambda: upload_file(server, fp, label, version_key, op, mtime, progress),
                                op, _retry_gate, _abort_event,
                            )
                            if not _abort_event.is_set():
                                with lock:
                                    stats["uploaded"] += 1
                        else:
                            with lock:
                                stats["uploaded"] += 1

                except OSError as e:
                    _warn(f"{op}: arquivo inacessível — ignorado ({e.strerror})")
                    with lock:
                        stats["skipped"] += 1
                except requests.RequestException as e:
                    _err(f"{op}: {e}")
                    with lock:
                        stats["errors"] += 1
                finally:
                    _update_bar()

            with ThreadPoolExecutor(max_workers=effective) as pool:
                futures = {pool.submit(process, fp, op): op for fp, op in pending}
                for future in as_completed(futures):
                    if exc := future.exception():
                        _err(f"Erro inesperado: {exc}")
                        with lock:
                            stats["errors"] += 1

    absorb_result = None
    if not dry_run:
        try:
            sync_version(server, label, version_key, all_paths)
        except requests.RequestException as e:
            _err(f"Sync: {e}")

        status = "failed" if stats["errors"] else "done"
        if (accumulate or smart_skip_used) and status == "done" and prev_done_key:
            try:
                absorb_result = _with_retries(
                    lambda: absorb_version(server, label, version_key, prev_done_key), "absorb")
            except Exception as e:  # noqa: BLE001
                _err(f"Absorb: {e}")
                absorb_result = None
            if not _absorb_ok(absorb_result, smart_skip_used, prev_cache):
                _err("Versao sem os arquivos herdados — marcada como failed para nao virar baseline vazia")
                status = "failed"
                with lock:
                    stats["errors"] += 1
        try:
            _with_retries(lambda: finish_version(server, label, version_key, status), "finish")
        except requests.RequestException as e:
            _err(f"Nao foi possivel fechar a versao ({e}) — ela fica 'running' ate a faxina do sistema")
            with lock:
                stats["errors"] += 1

        # Cache local: so grava o snapshot completo quando a versao nao usou
        # --accumulate (que herda arquivos ausentes localmente do servidor,
        # entao pending/files_snapshot nao refletiriam o conjunto real da
        # versao) — cache miss no proximo run so custa voltar ao fetch completo.
        if use_batch and not accumulate and status == "done":
            _save_local_hash_cache(label, version_key, files_snapshot)

    status_color = GREEN if not stats["errors"] else RED
    status_text  = "concluido" if not stats["errors"] else "com erros"

    lines = [
        f"[{DIM}]Label[/{DIM}]        [{AMBER}]{escape(f'[{label}]')}[/{AMBER}]",
        f"[{DIM}]Versao[/{DIM}]       [{TEXT}]{version_key}[/{TEXT}]",
        f"[{DIM}]Verificados[/{DIM}]  [{TEXT}]{total}[/{TEXT}]",
        f"[{GREEN}]Enviados[/{GREEN}]     [{GREEN}]{stats['uploaded']}[/{GREEN}]",
        f"[{GREEN}]Registrados[/{GREEN}]  [{GREEN}]{stats['registered']}[/{GREEN}]",
        f"[{DIM}]Cacheados[/{DIM}]    [{DIM}]{stats['fast']}[/{DIM}]",
        f"[{DIM}]Ignorados[/{DIM}]    [{DIM}]{stats['skipped']}[/{DIM}]",
    ]
    if stats["errors"]:
        lines.append(f"[bold {RED}]Erros[/bold {RED}]        [{RED}]{stats['errors']}[/{RED}]")
    if _abort_event.is_set():
        # Depois do abort as tarefas na fila saem sem contar em nada.
        processed = sum(stats.values())
        if total > processed:
            lines.append(f"[{DIM}]Nao enviados[/{DIM}] [{RED}]{total - processed}[/{RED}]  [{DIM}](backup abortado)[/{DIM}]")
    if absorb_result is not None:
        modo = "smart skip" if smart_skip_used else "modo acumulativo"
        lines.append(
            f"[{GREEN}]Herdados[/{GREEN}]     [{GREEN}]{absorb_result['inherited']}[/{GREEN}]"
            f"  [{DIM}]({modo})[/{DIM}]"
        )

    console.print()
    console.print(Panel(
        "\n".join(lines),
        title=f"[bold {status_color}]◈  backup {status_text}[/bold {status_color}]",
        border_style=status_color,
        padding=(0, 2),
    ))
    console.print()
    return stats


# -- List backups -------------------------------------------------------------
def list_backups(server=DEFAULT_SERVER, client_name=None):
    params = {}
    if client_name:
        params["client_name"] = client_name
    r = _session.get(f"{server}/backups", headers=build_headers(), params=params, timeout=10)
    r.raise_for_status()
    backups = r.json()

    if not backups:
        _info("Nenhum backup encontrado.")
        return

    table = Table(
        box=box.SIMPLE_HEAD,
        show_header=True,
        header_style=f"bold {DIM}",
        border_style=DIM,
        pad_edge=False,
        show_edge=False,
    )
    table.add_column("LABEL",         style=AMBER,  no_wrap=True, min_width=20)
    table.add_column("CLIENTE",       style=TEXT,   no_wrap=True, min_width=16)
    table.add_column("VERSÕES",       style=TEXT,   justify="right")
    table.add_column("ARQUIVOS",      style=TEXT,   justify="right")
    table.add_column("TAMANHO",       style=TEXT,   justify="right")
    table.add_column("ÚLTIMA VERSÃO", style=DIM,    no_wrap=True)

    for b in backups:
        table.add_row(
            escape(b["label"]),
            escape(b.get("client_name") or "—"),
            str(b["version_count"]),
            str(b["file_count"]),
            fmt_size(b["total_size_bytes"]),
            (b.get("last_version") or "—")[:19],
        )

    console.print()
    console.print(table)
    console.print()


# -- List versions ------------------------------------------------------------
def list_versions(label, server=DEFAULT_SERVER):
    r = _session.get(f"{server}/backups/{_q(label)}/versions",
                     headers=build_headers(), timeout=10)
    r.raise_for_status()
    versions = r.json()

    if not versions:
        _info(f"Nenhuma versao encontrada em {escape(f'[{label}]')}.")
        return

    _STATUS_STYLE = {
        "done":    GREEN,
        "failed":  RED,
        "running": AMBER,
    }

    table = Table(
        box=box.SIMPLE_HEAD,
        show_header=True,
        header_style=f"bold {DIM}",
        border_style=DIM,
        pad_edge=False,
        show_edge=False,
        title=f"[{AMBER}][{label}][/{AMBER}]",
        title_justify="left",
    )
    table.add_column("VERSÃO",   style=TEXT, no_wrap=True, min_width=22)
    table.add_column("STATUS",   no_wrap=True)
    table.add_column("ARQUIVOS", style=TEXT, justify="right")
    table.add_column("TAMANHO",  style=TEXT, justify="right")
    table.add_column("DURAÇÃO",  style=DIM,  justify="right")

    for v in versions:
        dur = v.get("duration_seconds")
        if dur is None:
            dur_str = "—"
        elif dur < 60:
            dur_str = f"{dur:.0f}s"
        elif dur < 3600:
            dur_str = f"{dur/60:.1f}min"
        else:
            dur_str = f"{dur/3600:.1f}h"

        status = v["status"]
        sc = _STATUS_STYLE.get(status, TEXT)
        table.add_row(
            escape(v["version_key"]),
            f"[{sc}]{escape(status)}[/{sc}]",
            str(v["file_count"]),
            fmt_size(v["total_size_bytes"]),
            dur_str,
        )

    console.print()
    console.print(table)
    console.print()


# -- Restore ------------------------------------------------------------------
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?=[\\/]|$)")


def _path_parts(path: str, windows: bool) -> list[str]:
    """Componentes de um original_path, para caminhos gravados em qualquer SO.

    O backup grava str(Path) nativo: "/home/ana/x" num cliente POSIX,
    "C:\\Users\\ana\\x" (ou "docs\\x" com --prefix) num cliente Windows. A barra
    invertida só é tratada como separador quando o caminho é de Windows — no
    POSIX ela é um caractere válido de nome de arquivo. A letra do drive vira um
    diretório ("C:\\Users" → C/Users), para arquivos de drives diferentes não se
    sobrescreverem no destino."""
    windows_style = (
        windows
        or bool(_WIN_DRIVE_RE.match(path))
        or path.startswith("\\\\")
        or ("\\" in path and "/" not in path)
    )
    if windows_style:
        path = _WIN_DRIVE_RE.sub(r"\1", path.replace("\\", "/"))
    return [p for p in path.split("/") if p not in ("", ".")]


def _restore_relative(original_path: str, path_prefix: Optional[str],
                      windows: bool = os.name == "nt") -> Optional[list[str]]:
    """Componentes do caminho relativo ao destino do restore, ou None se inseguro.

    Antes o relativo era original_path.lstrip("/"): no Windows, "C:\\Users\\..."
    continuava absoluto, `dest_root / relative` trocava a raiz inteira e a checagem
    de path traversal rejeitava TODOS os arquivos. O prefixo agora casa por
    componente ("docs" não casa com "docs2/x")."""
    parts = _path_parts(original_path, windows)
    if path_prefix:
        prefix = _path_parts(path_prefix, windows)
        head = parts[:len(prefix)]
        if windows:  # NTFS não diferencia maiúsculas
            head, prefix = [x.casefold() for x in head], [x.casefold() for x in prefix]
        if head == prefix:
            parts = parts[len(prefix):]
    if not parts or ".." in parts:
        return None
    return parts


def restore(destination, label, version_key, server=DEFAULT_SERVER,
            path_prefix=None, dry_run=False, overwrite=False, exclude=None,
            workers=4):
    dest_root = Path(destination)
    dest_root.mkdir(parents=True, exist_ok=True)

    _kv("Label",   label, AMBER)
    _kv("Versao",  version_key)
    _kv("Destino", str(dest_root))

    params = {"backup_label": label, "version_key": version_key}
    if path_prefix:
        params["path_prefix"] = path_prefix

    try:
        r = _session.get(f"{server}/files", headers=build_headers(), params=params, timeout=10)
        r.raise_for_status()
        files = r.json()
    except requests.RequestException as e:
        _err(f"Erro ao buscar arquivos: {e}")
        sys.exit(1)

    stats = {"restored": 0, "skipped": 0, "errors": 0}
    if not files:
        _info("Nenhum arquivo ativo nesta versao.")
        return stats

    _kv("Arquivos", str(len(files)))
    console.print()

    lock = threading.Lock()

    # Fase 1 (sequencial, sem I/O): filtros de path e seleção do que processar.
    to_process: list[tuple[int, str, Path, str, int, Optional[float]]] = []
    for record in files:
        file_id       = record["id"]
        original_path = record["original_path"]
        sha256        = record["sha256"]
        size          = record["size"]
        mtime         = record.get("mtime")

        parts = _restore_relative(original_path, path_prefix)
        dest_file = dest_root.joinpath(*parts) if parts else None

        # Defesa contra path traversal (zip-slip): ".." é recusado já nos
        # componentes, e o destino resolvido ainda precisa ficar dentro de
        # dest_root (cobre symlinks pré-existentes no destino).
        try:
            if dest_file is None:
                raise ValueError
            dest_file.resolve().relative_to(dest_root.resolve())
        except ValueError:
            _err(f"Caminho inseguro ignorado: {original_path!r}")
            stats["errors"] += 1
            continue
        relative = "/".join(parts)

        if Path(relative).name in IGNORED_NAMES:
            stats["skipped"] += 1
            continue

        if any(_excluded(part, relative, exclude or []) for part in Path(relative).parts):
            stats["skipped"] += 1
            continue

        to_process.append((file_id, relative, dest_file, sha256, size, mtime))

    # Fase 2 (paralela, mesmo padrão do backup): hash de existentes + download.
    with _make_progress() as progress:
        overall = progress.add_task("Restaurando", total=len(to_process))

        def _update_bar():
            with lock:
                desc = (f"[{GREEN}]✓ {stats['restored']}[/{GREEN}]  "
                        f"[{DIM}]⭆ {stats['skipped']}[/{DIM}]  "
                        f"[{RED}]✗ {stats['errors']}[/{RED}]")
            progress.update(overall, advance=1, description=desc)

        def _restore_one(item):
            file_id, relative, dest_file, sha256, size, mtime = item
            # Baixa num .nvpart ao lado e só troca pelo destino depois de conferir
            # o sha256: com --overwrite, o original era truncado antes do download
            # e uma queda de rede (ou hash errado) deixava o arquivo do usuário
            # pela metade ou apagado. Sem --overwrite, o parcial ficava para trás
            # e virava "DIFF" no run seguinte.
            part = dest_file.with_name(dest_file.name + ".nvpart")
            try:
                if dest_file.exists() and not overwrite:
                    match = sha256_file(dest_file) == sha256
                    label_str = "[identico]" if match else "[modificado — use --overwrite]"
                    _dim(f"{'SKIP' if match else 'DIFF'}  {relative}  {label_str}")
                    with lock:
                        stats["skipped"] += 1
                    return

                if dry_run:
                    _dim(f"DOWN  {relative}  ({fmt_size(size)})  [dry-run]")
                    return

                r = _session.get(f"{server}/files/{file_id}/download",
                                 headers=build_headers(), stream=True, timeout=120)
                r.raise_for_status()
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                total_bytes = int(r.headers.get("Content-Length", size))
                task_id = progress.add_task(
                    Path(relative).name[:40],
                    total=total_bytes / (1024 * 1024),
                )
                try:
                    with open(part, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            f.write(chunk)
                            progress.update(task_id, advance=len(chunk) / (1024 * 1024))
                finally:
                    progress.remove_task(task_id)

                if sha256_file(part) != sha256:
                    _err(f"Integridade falhou — {relative} descartado (o arquivo existente ficou intacto)")
                    part.unlink(missing_ok=True)
                    with lock:
                        stats["errors"] += 1
                    return
                if mtime:
                    try:
                        os.utime(part, (mtime, mtime))
                    except OSError:
                        pass
                os.replace(part, dest_file)
                with lock:
                    stats["restored"] += 1

            except requests.RequestException as e:
                part.unlink(missing_ok=True)
                _err(f"{relative}: {e}")
                with lock:
                    stats["errors"] += 1
            except OSError as e:
                # Permissão, disco cheio, etc. — sem isso, o erro subia por
                # list(pool.map(...)) e abortava o restore inteiro no meio,
                # em vez de contar como erro deste arquivo e seguir os demais.
                part.unlink(missing_ok=True)
                _err(f"{relative}: erro de E/S — {e.strerror or e}")
                with lock:
                    stats["errors"] += 1
            finally:
                _update_bar()

        if to_process:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                list(pool.map(_restore_one, to_process))

    total_attempted = stats["restored"] + stats["errors"]
    if not stats["errors"]:
        status_color = GREEN
        status_text  = "concluido"
    elif stats["restored"] == 0:
        status_color = RED
        status_text  = "falhou (nenhum arquivo restaurado)"
    else:
        status_color = AMBER
        status_text  = f"parcial ({stats['restored']}/{total_attempted} restaurados)"

    lines = [
        f"[{DIM}]Versao[/{DIM}]       [{TEXT}]{version_key}[/{TEXT}]",
        f"[{GREEN}]Restaurados[/{GREEN}]  [{GREEN}]{stats['restored']}[/{GREEN}]",
        f"[{DIM}]Ignorados[/{DIM}]    [{DIM}]{stats['skipped']}[/{DIM}]",
    ]
    if stats["errors"]:
        lines.append(f"[bold {RED}]Erros[/bold {RED}]        [{RED}]{stats['errors']}[/{RED}]")
        if stats["restored"] > 0:
            lines.append(
                f"[{DIM}]Dados[/{DIM}]        [{AMBER}]arquivos restaurados podem ser usados normalmente[/{AMBER}]"
            )

    console.print()
    console.print(Panel(
        "\n".join(lines),
        title=f"[bold {status_color}]◈  restore {status_text}[/bold {status_color}]",
        border_style=status_color,
        padding=(0, 2),
    ))
    console.print()
    return stats


# -- Cleanup ------------------------------------------------------------------
def _cleanup_label(label, keep, server=DEFAULT_SERVER):
    r = _session.post(
        f"{server}/backups/{_q(label)}/cleanup",
        json={"backup_label": label, "keep": keep},
        headers=build_headers(), timeout=30,
    )
    r.raise_for_status()
    result = r.json()
    removed = result.get("versions_removed", [])
    storage = result.get("storage_files_removed", 0)
    kept    = result["kept"]
    removed_tag = "na lixeira" if result.get("trashed") else "removidas"
    # Como admin, a remocao roda em background no servidor: storage_files_removed
    # nao e conhecido na resposta, e dizer "storage=0" seria enganoso.
    storage_tag = ("storage=em background" if result.get("scheduled")
                   else f"storage={storage}")
    _info(
        f"[{AMBER}]{escape(f'[{label}]')}[/{AMBER}]  "
        f"[{GREEN}]mantidas={kept}[/{GREEN}]  "
        f"[{RED}]{removed_tag}={len(removed)}[/{RED}]  "
        f"[{DIM}]{storage_tag}[/{DIM}]"
    )
    if result.get("trashed") and removed:
        _dim(f"  Restauraveis pelo admin ate {_fmt_purge_after(result.get('purge_after'))}.")
    for v in removed:
        _dim(f"  - {v}")
    return result


def _confirm(prompt: str, yes: bool) -> bool:
    """Confirmação interativa. --yes pula; sem terminal (cron) não dá para
    perguntar — antes o input() morria com EOFError e a retenção nunca rodava."""
    if yes:
        return True
    if not sys.stdin.isatty():
        _err("Sem terminal para confirmar — use --yes para rodar sem interacao (ex.: no cron)")
        sys.exit(2)
    return input(prompt).strip().lower() in ("s", "sim")


def cleanup(label=None, keep=5, server=DEFAULT_SERVER, yes=False) -> int:
    """Devolve quantos labels falharam (0 = tudo certo)."""
    if label:
        labels = [label]
    else:
        r = _session.get(f"{server}/backups", headers=build_headers(), timeout=10)
        r.raise_for_status()
        labels = [b["label"] for b in r.json()]
        if not labels:
            _info("Nenhum backup encontrado.")
            return 0
        _kv("Cleanup", f"todos os labels ({len(labels)} encontrados)  keep={keep}")

    console.print()
    if label:
        console.print(
            f"  [{AMBER}]Label:[/{AMBER}]  [{TEXT}]{escape(label)}[/{TEXT}]  "
            f"[{DIM}]manter as {keep} versoes mais recentes[/{DIM}]\n"
        )
    else:
        console.print(
            f"  [{AMBER}]Labels:[/{AMBER}]  [{TEXT}]{len(labels)} label(s)[/{TEXT}]  "
            f"[{DIM}]manter as {keep} versoes mais recentes por label[/{DIM}]\n"
        )
    if not _confirm("  Confirmar limpeza? [s/N] ", yes):
        _info("Operacao cancelada.")
        return 0

    console.print()
    total_versions = 0
    total_storage  = 0
    scheduled      = False
    failed         = 0
    for lbl in labels:
        try:
            result = _cleanup_label(lbl, keep, server)
            total_versions += len(result.get("versions_removed", []))
            total_storage  += result.get("storage_files_removed", 0)
            scheduled = scheduled or bool(result.get("scheduled"))
        except requests.RequestException as e:
            failed += 1
            _err(f"[{lbl}]: {e}")

    if len(labels) > 1:
        storage_line = ("em background" if scheduled else str(total_storage))
        console.print()
        console.print(Panel(
            f"[{DIM}]Labels processados[/{DIM}]  [{TEXT}]{len(labels)}[/{TEXT}]\n"
            f"[{RED}]Versoes removidas[/{RED}]   [{RED}]{total_versions}[/{RED}]\n"
            f"[{DIM}]Arquivos storage[/{DIM}]   [{DIM}]{storage_line}[/{DIM}]",
            title=f"[bold {AMBER}]◈  cleanup[/bold {AMBER}]",
            border_style=AMBER,
            padding=(0, 2),
        ))
    if scheduled:
        _dim("  A limpeza do storage segue em background no servidor "
             "(acompanhe em Atividade no dashboard).")
    console.print()
    return failed


# -- Delete label -------------------------------------------------------------
def delete_label(label, server=DEFAULT_SERVER, force=False):
    if not force:
        console.print(
            f"\n  [{RED}]Atenção:[/{RED}] isso remove o label [{AMBER}]{escape(f'[{label}]')}[/{AMBER}] "
            f"e [{RED}]TODAS[/{RED}] as suas versoes.\n"
        )
        if not _confirm("  Confirmar? [s/N] ", False):
            _info("Operacao cancelada.")
            return
    try:
        result = delete_label_api(server, label)
        if result.get("trashed"):
            _ok(f"Label {escape(f'[{label}]')} enviado a lixeira do servidor — o admin pode restaura-lo "
                f"ate {_fmt_purge_after(result.get('purge_after'))}.")
        else:
            _ok(f"Label {escape(f'[{label}]')} excluido. Limpeza do storage iniciada em background.")
    except requests.RequestException as e:
        _err(f"Erro ao excluir label: {e}")
        sys.exit(1)


# -- Cleanup orphans ----------------------------------------------------------
def cleanup_orphans(server=DEFAULT_SERVER):
    _info("Iniciando limpeza de arquivos orfaos...")
    try:
        with console.status(f"[{DIM}]Aguardando servidor (pode demorar alguns minutos)...[/{DIM}]"):
            result = force_cleanup_orphans_api(server)
        files  = result.get("files_removed", 0)
        freed  = result.get("bytes_freed", 0)
        _ok(f"Limpeza concluida: {files} arquivo(s) removido(s), {fmt_size(freed)} liberados")
    except requests.RequestException as e:
        _err(f"Erro na limpeza: {e}")
        sys.exit(1)


# -- Re-replication -----------------------------------------------------------
def rereplicate(server=DEFAULT_SERVER):
    _info("Iniciando re-replicacao de conteudos sub-replicados...")
    try:
        with console.status(f"[{DIM}]Replicando (pode demorar varios minutos dependendo do volume)...[/{DIM}]"):
            result     = force_rereplicate_api(server)
        replicated = result.get("replicated", 0)
        skipped    = result.get("skipped", 0)
        target     = result.get("target_copies", 0)
        _ok(
            f"Re-replicacao concluida: {replicated} arquivo(s) replicado(s), "
            f"{skipped} pulado(s) — alvo: {target} copia(s)"
        )
        if skipped:
            _warn(
                f"{skipped} arquivo(s) nao puderam ser replicados (volume degraded). "
                f"Recupere o disco e execute novamente."
            )
    except requests.RequestException as e:
        _err(f"Erro na re-replicacao: {e}")
        sys.exit(1)


# -- Reconcile replication ----------------------------------------------------
def reconcile_replication(server=DEFAULT_SERVER):
    _info("Reconciliando replicacao (limpeza de excesso + re-replicacao de faltantes)...")
    try:
        with console.status(f"[{DIM}]Reconciliando (pode demorar varios minutos dependendo do volume)...[/{DIM}]"):
            result     = force_reconcile_api(server)
        replicated = result.get("replicated", 0)
        skipped    = result.get("skipped", 0)
        cleaned    = result.get("cleaned", 0)
        target     = result.get("target_copies", 0)
        _ok(
            f"Reconciliacao concluida: {replicated} replicado(s), "
            f"{cleaned} copia(s) excedente(s) removida(s), "
            f"{skipped} pulado(s) — alvo: {target} copia(s)"
        )
        if skipped:
            _warn(
                f"{skipped} arquivo(s) sem fonte acessivel (volume degraded). "
                f"Recupere o disco e execute novamente."
            )
    except requests.RequestException as e:
        _err(f"Erro na reconciliacao: {e}")
        sys.exit(1)


# -- Encrypt existing ---------------------------------------------------------
def encrypt_existing(server=DEFAULT_SERVER):
    console.print(
        f"\n  [{RED}]Atenção:[/{RED}] isso cifra [{AMBER}]TODOS[/{AMBER}] os arquivos "
        f"não cifrados no storage. [{RED}]Esta operação é irreversível.[/{RED}]\n"
    )
    if not _confirm("  Confirmar? [s/N] ", False):
        _info("Operacao cancelada.")
        return
    _info("Iniciando criptografia de arquivos existentes...")
    try:
        import time
        t0        = time.monotonic()
        result    = force_encrypt_existing_api(server)
        elapsed   = time.monotonic() - t0
        encrypted = result.get("files_encrypted", 0)
        processed = result.get("bytes_processed", 0)
        skipped   = result.get("skipped", 0)
        console.print(Panel(
            f"[{GREEN}]Criptografados[/{GREEN}]  [{GREEN}]{encrypted}[/{GREEN}]\n"
            f"[{DIM}]Processados[/{DIM}]     [{TEXT}]{fmt_size(processed)}[/{TEXT}]\n"
            f"[{DIM}]Ja cifrados[/{DIM}]     [{DIM}]{skipped} (pulados)[/{DIM}]\n"
            f"[{DIM}]Tempo[/{DIM}]           [{TEXT}]{elapsed:.1f}s[/{TEXT}]",
            title=f"[bold {GREEN}]◈  encrypt-existing concluido[/bold {GREEN}]",
            border_style=GREEN,
            padding=(0, 2),
        ))
        if skipped:
            _warn(
                f"{skipped} arquivo(s) pulado(s) — volume degraded ou erro de I/O. "
                f"Recupere o disco e execute novamente."
            )
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            _err("Servidor nao suporta criptografia (requer NestVault v3.1+)")
        elif e.response is not None and e.response.status_code == 400:
            _err("Criptografia nao habilitada no servidor (ENCRYPTION_ENABLED=false)")
        else:
            _err(str(e))
        sys.exit(1)
    except requests.RequestException as e:
        _err(f"Erro na criptografia: {e}")
        sys.exit(1)


# -- CLI ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description=f"NestVault {VERSION} — backup com deduplicacao e criptografia",
        epilog="Codigos de saida: 0 sucesso; 1 backup/restore/cleanup com erros; 2 uso incorreto "
               "(ex.: confirmacao necessaria sem terminal).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # backup
    pb = sub.add_parser("backup", help="Cria nova versao de backup")
    pb.add_argument("directory", help="Diretório a fazer backup")
    pb.add_argument("--label", required=True)
    pb.add_argument("--server", default=DEFAULT_SERVER)
    pb.add_argument("--prefix", default=None)
    pb.add_argument("--client", default=None)
    pb.add_argument("--exclude", nargs="+", action="append", default=[], metavar="PADRAO",
                    help="Nomes ou caminhos relativos a ignorar; aceita curingas (*.tmp, cache, docs/build). "
                         "Pode repetir a opcao.")
    pb.add_argument("--follow-symlinks", action="store_true", dest="follow_symlinks",
                    help="Inclui o conteudo apontado por symlinks de arquivo (padrao: ignorados)")
    pb.add_argument("--one-file-system", action="store_true", dest="one_file_system",
                    help="Nao entra em pontos de montagem (discos externos, shares, pastas de nuvem)")
    pb.add_argument("--workers", type=int, default=4)
    pb.add_argument("--hash-workers", type=int, default=None, dest="hash_workers",
                    help="Processos paralelos para calcular SHA256 (padrao: os.cpu_count())")
    pb.add_argument("--batch-size", type=int, default=100, dest="batch_size",
                    help="Arquivos por request no /check/batch (padrao: 100)")
    pb.add_argument("--accumulate", action="store_true",
                    help="Herda arquivos ausentes da versao anterior (ideal para galerias)")
    pb.add_argument("--full-rescan-days", type=float, default=7.0, dest="full_rescan_days",
                    help="Idade maxima (dias) da ultima versao 'done' para usar o smart skip "
                         "(pular hash/check/upload via /absorb quando nada mudou); acima disso "
                         "forca uma verificacao completa (padrao: 7)")
    pb.add_argument("--dry-run", action="store_true")
    pb.add_argument("--verbose", action="store_true",
                    help="Mostra logs de arquivos cacheados e ignorados")

    # backups
    pl = sub.add_parser("backups", help="Lista todos os backups")
    pl.add_argument("--server", default=DEFAULT_SERVER)
    pl.add_argument("--client", default=None)

    # versions
    pv = sub.add_parser("versions", help="Lista versoes de um backup")
    pv.add_argument("--label", required=True)
    pv.add_argument("--server", default=DEFAULT_SERVER)

    # restore
    pr = sub.add_parser("restore", help="Restaura uma versao especifica")
    pr.add_argument("destination", help="Diretório de destino para restauração")
    pr.add_argument("--label", required=True)
    pr.add_argument("--version", required=True, dest="version_key",
                    help="Chave da versao (ex: 2026-04-25T10:42:31)")
    pr.add_argument("--server", default=DEFAULT_SERVER)
    pr.add_argument("--prefix", default=None)
    pr.add_argument("--overwrite", action="store_true")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--exclude", nargs="+", action="append", default=[], metavar="PADRAO",
                    help="Nomes de diretório (ou curingas) a ignorar durante o restore; pode repetir")
    pr.add_argument("--workers", type=int, default=4,
                    help="Downloads paralelos (padrao: 4)")

    # cleanup
    pc = sub.add_parser("cleanup", help="Remove versoes antigas de um ou todos os backups")
    grp = pc.add_mutually_exclusive_group()
    grp.add_argument("--label", default=None, help="Label especifico a limpar")
    grp.add_argument("--all", action="store_true", help="Limpar todos os labels")
    pc.add_argument("--keep", type=int, default=5,
                    help="Versoes a manter por label (padrao: 5)")
    pc.add_argument("--server", default=DEFAULT_SERVER)
    pc.add_argument("-y", "--yes", action="store_true",
                    help="Sem confirmacao interativa (obrigatorio fora de um terminal, ex.: cron)")

    # delete-label
    pdl = sub.add_parser("delete-label", help="Exclui um label e todas as suas versoes")
    pdl.add_argument("--label", required=True)
    pdl.add_argument("--server", default=DEFAULT_SERVER)
    pdl.add_argument("--force", action="store_true", help="Sem confirmacao interativa")

    # cleanup-orphans
    pco = sub.add_parser("cleanup-orphans", help="Forca limpeza de arquivos sem backup associado")
    pco.add_argument("--server", default=DEFAULT_SERVER)

    # rereplicate
    prr = sub.add_parser(
        "rereplicate",
        help="Re-replica arquivos sub-replicados (apos adicionar disco ou alterar REPLICATION_FACTOR)",
    )
    prr.add_argument("--server", default=DEFAULT_SERVER)

    # reconcile-replication
    prc = sub.add_parser(
        "reconcile-replication",
        help="Reconcilia replicacao: remove excesso ou replica faltantes conforme REPLICATION_FACTOR",
    )
    prc.add_argument("--server", default=DEFAULT_SERVER)

    # encrypt-existing
    pee = sub.add_parser(
        "encrypt-existing",
        help="Cifra arquivos existentes no storage (requer ENCRYPTION_ENABLED=true no servidor)",
    )
    pee.add_argument("--server", default=DEFAULT_SERVER)

    args = parser.parse_args()

    if hasattr(args, "label") and args.label is not None and not args.label.strip():
        parser.error("--label nao pode ser vazio")

    if hasattr(args, "server") and not (args.server or "").startswith(("http://", "https://")):
        parser.error(f"--server invalido: {args.server!r}. Use http://host:porta ou https://host:porta")

    # --exclude aceita "a b" (nargs) e repetição (append): achata a lista de listas.
    if hasattr(args, "exclude"):
        args.exclude = [p for group in args.exclude for p in (group if isinstance(group, list) else [group])]

    _header()

    if args.command == "backup":
        _kv("Comando", "BACKUP")
        stats = backup_directory(
            args.directory, args.label, args.server,
            args.dry_run, args.prefix, args.exclude,
            args.client, args.workers, args.verbose, args.batch_size,
            args.hash_workers, accumulate=args.accumulate,
            full_rescan_days=args.full_rescan_days,
            follow_symlinks=args.follow_symlinks, one_file_system=args.one_file_system,
        )
        # Exit code real: cron/systemd viam sucesso mesmo com a versão "failed".
        if stats["errors"]:
            sys.exit(1)

    elif args.command == "backups":
        list_backups(args.server, args.client)

    elif args.command == "versions":
        list_versions(args.label, args.server)

    elif args.command == "restore":
        _kv("Comando", "RESTORE")
        stats = restore(
            args.destination, args.label, args.version_key,
            args.server, args.prefix, args.dry_run, args.overwrite,
            exclude=args.exclude, workers=args.workers,
        )
        if stats["errors"]:
            sys.exit(1)

    elif args.command == "cleanup":
        _kv("Comando", "CLEANUP")
        if getattr(args, "all", False):
            failed = cleanup(label=None, keep=args.keep, server=args.server, yes=args.yes)
        elif args.label:
            failed = cleanup(label=args.label, keep=args.keep, server=args.server, yes=args.yes)
        else:
            _err("Informe --label <nome> ou --all")
            sys.exit(2)
        if failed:
            sys.exit(1)

    elif args.command == "delete-label":
        _kv("Comando", "DELETE-LABEL")
        delete_label(args.label, args.server, args.force)

    elif args.command == "cleanup-orphans":
        _kv("Comando", "CLEANUP-ORPHANS")
        cleanup_orphans(args.server)

    elif args.command == "rereplicate":
        _kv("Comando", "REREPLICATE")
        rereplicate(args.server)

    elif args.command == "reconcile-replication":
        _kv("Comando", "RECONCILE-REPLICATION")
        reconcile_replication(args.server)

    elif args.command == "encrypt-existing":
        _kv("Comando", "ENCRYPT-EXISTING")
        encrypt_existing(args.server)


if __name__ == "__main__":
    import multiprocessing
    # Binarios congelados (PyInstaller) no Linux precisam de 'spawn' explicito para que
    # freeze_support() intercepte corretamente os workers do ProcessPoolExecutor.
    # Sem isso, workers re-executam o binario inteiro e chamam main() com modulo
    # parcialmente inicializado, causando server="" e MissingSchema.
    if getattr(sys, "frozen", False) and sys.platform == "linux":
        multiprocessing.set_start_method("spawn", force=True)
    multiprocessing.freeze_support()
    main()

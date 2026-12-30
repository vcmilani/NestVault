"""Envio de alertas para o administrador (v10.2.0).

Hoje o único canal é o bot do Telegram já configurado para o digest diário
(digest.telegram_bot_token / digest.telegram_chat_id). Lê a config a cada envio,
então uma troca de token pela tela /settings vale na hora.

Sem rede (v10.7.0), a mensagem entra numa fila em disco e queue_loop() envia todas,
em ordem, quando a conexão volta — inclusive depois de um reinício. A fila é um
arquivo ao lado do config.json, e não uma tabela: há quem avise no meio de uma
transação (gravar no SQLite por outra sessão travaria), e o banco pode estar no
disco que acabou de cair.

Sem token/chat_id configurado o alerta só vai para o log — nunca levanta: quem
chama (jobs do scheduler, requests) não deve falhar porque o Telegram caiu.
"""
import asyncio
import json
import logging
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path

import httpx

import config

log = logging.getLogger("backup-server")

_TIMEOUT = 15
_MAX_LEN = 4096         # limite do Telegram por mensagem
_QUEUE_MAX = 200        # passando disso, saem as mais antigas
_FLUSH_INTERVAL = 30.0
_FLUSH_SPACING = 1.0    # o Telegram limita a ~1 mensagem/s por chat

_queue: list[dict] | None = None  # None = ainda não lida do disco
_queue_lock = threading.Lock()


def _target() -> tuple[str, str] | None:
    token = config.get("digest.telegram_bot_token")
    chat_id = config.get("digest.telegram_chat_id")
    if not token or not chat_id:
        return None
    return token, chat_id


def is_configured() -> bool:
    return _target() is not None


def _url(token: str) -> str:
    return f"https://api.telegram.org/bot{token}/sendMessage"


def _payload(chat_id: str, text: str, parse_mode: str | None) -> dict:
    body = {"chat_id": chat_id, "text": text}
    if parse_mode:
        body["parse_mode"] = parse_mode
    return body


# -- Fila -----------------------------------------------------------------------

def _queue_path() -> Path:
    return Path(config.path()).parent / "telegram_queue.json"


def _load_locked() -> list[dict]:
    global _queue
    if _queue is None:
        try:
            raw = json.loads(_queue_path().read_text(encoding="utf-8"))
            _queue = [m for m in raw if isinstance(m, dict) and {"id", "text", "at"} <= m.keys()]
        except FileNotFoundError:
            _queue = []
        except (OSError, ValueError, TypeError) as e:
            log.error(f"[notify] fila do Telegram ilegível ({e}) — começando vazia")
            _queue = []
    return _queue


def _save_locked() -> None:
    """Grava a fila. Se o disco falhar, ela continua valendo em memória."""
    path = _queue_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        if not _queue:
            path.unlink(missing_ok=True)
            return
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(_queue, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as e:
        log.error(f"[notify] não foi possível gravar a fila do Telegram: {e}")


def _enqueue(text: str, tag: str, parse_mode: str | None) -> None:
    with _queue_lock:
        q = _load_locked()
        q.append({"id": uuid.uuid4().hex, "text": text, "tag": tag, "parse_mode": parse_mode,
                  "at": datetime.now().isoformat(timespec="seconds")})
        dropped = len(q) - _QUEUE_MAX
        if dropped > 0:
            del q[:dropped]
            log.warning(f"[notify] fila do Telegram cheia — {dropped} mensagem(ns) mais antiga(s) descartada(s)")
        _save_locked()


def _dequeue(msg_id: str) -> None:
    with _queue_lock:
        q = _load_locked()
        q[:] = [m for m in q if m["id"] != msg_id]
        _save_locked()


def pending() -> int:
    with _queue_lock:
        return len(_load_locked())


def _delayed_text(msg: dict) -> str:
    """Diz quando a mensagem foi gerada: "disco inacessível" chegando horas depois,
    sem a hora, pareceria um problema de agora."""
    try:
        at = f"{datetime.fromisoformat(msg['at']):%d/%m %H:%M}"
    except (ValueError, TypeError):
        return msg["text"]
    text = f"🕒 Mensagem de {at}, enviada com atraso por falta de conexão\n\n{msg['text']}"
    return text if len(text) <= _MAX_LEN else msg["text"]


async def flush() -> int:
    """Envia as mensagens represadas, da mais antiga para a mais nova. Para na
    primeira que não passar (o resto fica para a próxima). Devolve quantas saíram."""
    sent = 0
    while True:
        with _queue_lock:
            msg = next(iter(_load_locked()), None)
        target = _target()
        if msg is None or target is None:
            break
        token, chat_id = target
        if sent:
            await asyncio.sleep(_FLUSH_SPACING)
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                r = await client.post(_url(token), json=_payload(chat_id, _delayed_text(msg),
                                                                 msg.get("parse_mode")))
        except Exception as e:
            log.debug(f"[notify] Telegram ainda fora de alcance: {e}")
            break
        if r.status_code == 200:
            sent += 1
        elif r.status_code == 400:
            # Mensagem recusada pelo conteúdo: insistir prenderia todas as outras.
            log.error(f"[notify] Telegram recusou mensagem da fila, descartada: {r.text}")
        else:
            log.warning(f"[notify] Telegram retornou {r.status_code} — fila mantida: {r.text}")
            break
        await asyncio.to_thread(_dequeue, msg["id"])
    if sent:
        log.info(f"[notify] {sent} mensagem(ns) represada(s) enviada(s) via Telegram")
    return sent


async def queue_loop() -> None:
    """Task do lifespan: esvazia a fila quando a conexão volta."""
    while True:
        await asyncio.sleep(_FLUSH_INTERVAL)
        try:
            if pending():
                await flush()
        except Exception:
            log.exception("[notify] erro ao esvaziar a fila — seguindo para o próximo ciclo")


# -- Envio ----------------------------------------------------------------------

def _accepted(r: httpx.Response, tag: str) -> bool | None:
    """True = entregue; False = recusada; None = falha passageira do Telegram."""
    if r.status_code == 200:
        log.info(f"[{tag}] mensagem enviada via Telegram")
        return True
    log.error(f"[{tag}] Telegram retornou {r.status_code}: {r.text}")
    return None if r.status_code == 429 or r.status_code >= 500 else False


def _not_configured(text: str, tag: str) -> bool:
    log.warning(f"[{tag}] Telegram não configurado — alerta só no log: {text}")
    return False


async def send(text: str, *, tag: str = "notify", parse_mode: str | None = None) -> bool:
    """Envia `text` ao admin. True se foi entregue ou entrou na fila de envio."""
    target = _target()
    if not target:
        return _not_configured(text, tag)
    token, chat_id = target
    ok = None
    if not pending():  # com fila, entra atrás dela para manter a ordem
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                r = await client.post(_url(token), json=_payload(chat_id, text, parse_mode))
            ok = _accepted(r, tag)
        except httpx.TransportError as e:
            log.warning(f"[{tag}] sem conexão com o Telegram ({e!r}) — mensagem na fila")
        except Exception as e:
            log.error(f"[{tag}] falha ao enviar para o Telegram: {e}")
            return False
    if ok is None:
        await asyncio.to_thread(_enqueue, text, tag, parse_mode)
        return True
    return ok


def send_sync(text: str, *, tag: str = "notify", parse_mode: str | None = None) -> bool:
    """Mesmo que send(), para jobs síncronos (threads do scheduler/requests sync)."""
    target = _target()
    if not target:
        return _not_configured(text, tag)
    token, chat_id = target
    ok = None
    if not pending():
        try:
            r = httpx.post(_url(token), json=_payload(chat_id, text, parse_mode), timeout=_TIMEOUT)
            ok = _accepted(r, tag)
        except httpx.TransportError as e:
            log.warning(f"[{tag}] sem conexão com o Telegram ({e!r}) — mensagem na fila")
        except Exception as e:
            log.error(f"[{tag}] falha ao enviar para o Telegram: {e}")
            return False
    if ok is None:
        _enqueue(text, tag, parse_mode)
        return True
    return ok

"""Alerta de disco inacessível (v10.7.0).

O storage.volume_health_monitor chama check() a cada rodada: volume que saiu do ar
→ um aviso no Telegram; quando volta, um segundo aviso. Discos que caem juntos
(queda de energia) saem numa mensagem só.

O estado fica em memória: reiniciar com o disco ainda fora repete o aviso uma vez.
"""
import logging

import notify
import storage

log = logging.getLogger("backup-server")

_alerted: set = set()


def _delivered(text: str) -> bool:
    """False só quando vale tentar de novo (Telegram recusou, ex.: token errado). Sem
    rede, o notify já guarda a mensagem na fila; sem Telegram configurado, repetir a
    cada rodada só encheria o log."""
    return notify.send_sync(text, tag="volume") or not notify.is_configured()


def _down_text(down: dict) -> str:
    total = len(storage.STORAGE_VOLUMES)
    available = total - len(storage.down_volumes())
    if available:
        left = f"{available} de {total} disco(s) de backup seguem em uso."
    else:
        left = "Nenhum disco de backup disponível: os backups podem falhar."
    return ("🔌 NestVault: disco(s) inacessível(is)\n"
            + "\n".join(f"• {v}: {reason}" for v, reason in down.items())
            + f"\n\n{left}\n"
            "Confira a energia e o cabo USB. Se o disco continuar assim, desmonte e monte "
            "de novo (umount -l e mount) ou reinicie o servidor. "
            "Ele volta a ser usado sozinho quando responder.")


def check() -> dict:
    """Uma rodada. Devolve {"alerted": [...], "recovered": [...]} (também usado nos testes)."""
    down = storage.down_volumes()
    new = {v: reason for v, reason in down.items() if v not in _alerted}
    back = [v for v in storage.STORAGE_VOLUMES if v in _alerted and v not in down]
    alerted, recovered = [], []
    if new and _delivered(_down_text(new)):
        _alerted.update(new)
        alerted = list(new)
    if back and _delivered("✅ NestVault: disco(s) de volta\n" + "\n".join(f"• {v}" for v in back)):
        _alerted.difference_update(back)
        recovered = back
    return {"alerted": alerted, "recovered": recovered}

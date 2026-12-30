"""Fila do Telegram (v10.7.0): sem rede a mensagem espera e sai quando a conexão volta."""
import asyncio
import json
import stat

import httpx
import pytest

import notify


class FakeTelegram:
    """`status`: código fixo, ou função(texto) → código. online=False = sem rede."""
    def __init__(self):
        self.online, self.status, self.got, self.attempts = True, 200, [], 0

    def answer(self, body):
        self.attempts += 1
        if not self.online:
            raise httpx.ConnectError("Temporary failure in name resolution")
        code = self.status(body["text"]) if callable(self.status) else self.status
        if code == 200:
            self.got.append(body)
        return httpx.Response(code, text="x")

    @property
    def texts(self):
        return [b["text"] for b in self.got]


@pytest.fixture
def tg(tmp_path, monkeypatch):
    fake = FakeTelegram()

    async def apost(self, url, json=None, **k):
        return fake.answer(json)
    monkeypatch.setattr(notify, "_target", lambda: ("tok", "42"))
    monkeypatch.setattr(notify, "_queue_path", lambda: tmp_path / "telegram_queue.json")
    monkeypatch.setattr(notify, "_FLUSH_SPACING", 0)
    monkeypatch.setattr(notify.httpx, "post", lambda url, json=None, **k: fake.answer(json))
    monkeypatch.setattr(notify.httpx.AsyncClient, "post", apost)
    fake.file = tmp_path / "telegram_queue.json"
    return fake


def _flush():
    return asyncio.run(notify.flush())


def test_com_rede_envia_direto(tg):
    assert notify.send_sync("oi") is True
    assert tg.texts == ["oi"] and notify.pending() == 0 and not tg.file.exists()


def test_sem_rede_represa_e_envia_todas_em_ordem(tg):
    tg.online = False
    assert notify.send_sync("um") is True
    assert asyncio.run(notify.send("dois", parse_mode="Markdown")) is True
    assert notify.send_sync("tres") is True
    assert tg.attempts == 1  # com fila, as seguintes não esperam outro timeout
    assert _flush() == 0 and notify.pending() == 3

    tg.online = True
    notify.send_sync("quatro")  # a rede voltou, mas não fura a fila
    assert tg.got == []
    assert _flush() == 4
    assert [t.split("\n\n")[-1] for t in tg.texts] == ["um", "dois", "tres", "quatro"]
    assert all("enviada com atraso" in t for t in tg.texts)
    assert [b.get("parse_mode") for b in tg.got] == [None, "Markdown", None, None]
    assert notify.pending() == 0 and not tg.file.exists()


def test_fila_sobrevive_a_reinicio(tg):
    tg.online = False
    notify.send_sync("antes")
    assert stat.S_IMODE(tg.file.stat().st_mode) == 0o600
    notify._queue = None  # reinício
    tg.online = True
    assert _flush() == 1
    assert tg.texts[0].endswith("antes")


def test_arquivo_corrompido_nao_derruba_envio(tg):
    tg.file.write_text("{lixo")
    notify._queue = None
    assert notify.send_sync("oi") is True
    assert tg.texts == ["oi"]


def test_queda_no_meio_mantem_o_resto(tg):
    tg.online = False
    for t in ("um", "dois", "tres"):
        notify.send_sync(t)
    tg.online = True
    tg.status = lambda text: 502 if text.endswith("dois") else 200
    assert _flush() == 1
    assert [m["text"] for m in json.loads(tg.file.read_text())] == ["dois", "tres"]
    tg.status = 200
    assert _flush() == 2


def test_mensagem_recusada_nao_prende_as_outras(tg):
    tg.online = False
    for t in ("ruim", "boa"):
        notify.send_sync(t)
    tg.online = True
    tg.status = lambda text: 400 if text.endswith("ruim") else 200
    assert _flush() == 1
    assert tg.texts[0].endswith("boa") and notify.pending() == 0


@pytest.mark.parametrize("code,queued", [(429, 1), (503, 1), (400, 0), (401, 0)])
def test_so_falha_passageira_entra_na_fila(tg, code, queued):
    tg.status = code
    assert notify.send_sync("x") is bool(queued)
    assert notify.pending() == queued


def test_limite_descarta_as_mais_antigas(tg, monkeypatch):
    monkeypatch.setattr(notify, "_QUEUE_MAX", 2)
    tg.online = False
    for t in ("a", "b", "c"):
        notify.send_sync(t)
    assert [m["text"] for m in notify._queue] == ["b", "c"]


def test_sem_configuracao_nao_enfileira(tg, monkeypatch):
    monkeypatch.setattr(notify, "_target", lambda: None)
    assert notify.send_sync("x") is False
    assert notify.pending() == 0


def test_loop_esvazia_quando_a_rede_volta(tg, monkeypatch):
    monkeypatch.setattr(notify, "_FLUSH_INTERVAL", 0.01)
    tg.online = False
    notify.send_sync("x")

    async def run():
        task = asyncio.create_task(notify.queue_loop())
        await asyncio.sleep(0.05)
        assert notify.pending() == 1
        tg.online = True
        for _ in range(300):
            if not notify.pending():
                break
            await asyncio.sleep(0.01)
        task.cancel()
    asyncio.run(run())
    assert len(tg.got) == 1

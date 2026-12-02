"""Режим «модель-заглушка» (задача 5.0-stub) сквозь приложение: API (чат потоком, черновик,
«Отправить», лента, память) и настоящий воркер конвейера на тестовой БД, модели — из настроек
(``FEELINGS_LLM_PROVIDER=stub``, ``ChatRuntime`` без подставленных моделей), эмбеддер — из
настроек (``HashingEmbedder``). Внешняя сеть заблокирована (разрешён только loopback тестовой
БД); поставщик OpenRouter и его каталог цен не создаются вовсе.

Изоляция пар (ТЗ §6.1, §6.2, §9.2 п.1): вход заглушки от имени получателя и ответы API получателю
не содержат личного автора (метки чата, памяти, остановленного сообщения); агент получателя видит
только одобренный оригинал. Данные выдуманные."""

from __future__ import annotations

import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai import models
from app.ai.embeddings import HashingEmbedder, to_pgvector
from app.ai.prompts import V0
from app.ai.stub_mode import TEST_MARK, StubProvider
from app.api.chat import ChatRuntime
from app.config import Settings, get_settings
from app.core import crypto
from app.core.limits import MemoryDailyLimit
from app.db import make_sessionmaker
from app.main import app
from app.workers.pipeline import PipelineSettings, PipelineWorker
from tests._isolation_kit import V1, Person, enter, mark, marks_in, pair_up, settings, su
from tests.test_chat_a8 import KEYS
from tests.test_chat_api_a8 import call, stream_ok
from tests.test_pipeline_db import _park

SM = async_sessionmaker[AsyncSession]
CHAT = f"{V1}/chat/messages"
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def stub_settings() -> Settings:
    return settings().model_copy(update={"llm_provider": "stub"})


# =============================================================== сеть: только loopback БД


@pytest.fixture
def no_external_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_gai = socket.getaddrinfo

    def local(addr: Any) -> bool:
        return isinstance(addr, str | bytes) or (isinstance(addr, tuple) and addr[0] in LOOPBACK)

    def connect(self: socket.socket, addr: Any) -> Any:
        if not local(addr):
            attempts.append(f"connect {addr!r}")
            raise OSError("внешняя сеть заблокирована тестом")
        return real_connect(self, addr)

    def connect_ex(self: socket.socket, addr: Any) -> Any:
        if not local(addr):
            attempts.append(f"connect_ex {addr!r}")
            raise OSError("внешняя сеть заблокирована тестом")
        return real_connect_ex(self, addr)

    def gai(host: Any, *a: Any, **k: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else host
        if name is not None and name not in LOOPBACK:
            attempts.append(f"getaddrinfo {name!r}")
            raise socket.gaierror("внешняя сеть заблокирована тестом")
        return real_gai(host, *a, **k)

    def no_openrouter(*a: Any, **k: Any) -> Any:
        attempts.append("openrouter")
        raise AssertionError("в режиме заглушки OpenRouter не создаётся")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", gai)
    monkeypatch.setattr(models, "fetch_price", no_openrouter)
    monkeypatch.setattr(models, "OpenRouterProvider", no_openrouter)
    monkeypatch.setattr(models, "openrouter_models_async", no_openrouter)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    yield attempts
    assert attempts == []


# =============================================================== запись входов заглушки


@dataclass
class Spy:
    """Что ушло бы в модель (вход заглушки) — по фазам сценария."""

    phase: str = ""
    inputs: dict[str, list[str]] = field(default_factory=dict)
    models_seen: set[str] = field(default_factory=set)

    def add(self, model: str, system: str, messages: Any) -> None:
        self.models_seen.add(model)
        text = "\n".join([system, *(m.content for m in messages)])
        self.inputs.setdefault(self.phase, []).append(text)

    def seen(self, phase: str) -> str:
        return "\n".join(self.inputs.get(phase, []))


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Spy:
    s = Spy()
    real_complete = StubProvider.complete_json
    real_stream = StubProvider.stream_text

    async def complete_json(self: StubProvider, **kw: Any) -> Any:
        s.add(self.model, kw["system"], kw["messages"])
        return await real_complete(self, **kw)

    def stream_text(self: StubProvider, **kw: Any) -> Any:
        s.add(self.model, kw["system"], kw["messages"])
        return real_stream(self, **kw)

    monkeypatch.setattr(StubProvider, "complete_json", complete_json)
    monkeypatch.setattr(StubProvider, "stream_text", stream_text)
    return s


@dataclass
class Env:
    http: httpx.AsyncClient
    engine: AsyncEngine
    rt: ChatRuntime
    people: list[Person] = field(default_factory=list)
    seen: dict[str, list[str]] = field(default_factory=dict)

    async def enter(self, label: str) -> Person:
        p = await enter(self.http, self.engine, label)
        self.people.append(p)
        return p

    async def req(self, p: Person, method: str, path: str, **kw: Any) -> httpx.Response:
        r = await self.http.request(method, f"{V1}{path}", headers=p.h, **kw)
        self.seen.setdefault(p.label, []).append(r.text)
        return r

    async def chat(self, p: Person, body: str) -> list[tuple[str, dict[str, Any]]]:
        r = await call("POST", CHAT, headers=p.h, body={"text": body})
        evs = stream_ok(r)
        self.seen.setdefault(p.label, []).append(r.body)
        await self.rt.drain()
        return evs


@pytest.fixture
async def env(engine: AsyncEngine, sessionmaker: SM) -> AsyncIterator[Env]:
    # Модели не подставлены: ChatRuntime берёт их из настроек (как в продукте), эмбеддер — тоже.
    rt = ChatRuntime(
        limiter=MemoryDailyLimit(), embedder=models.configured_embedder(stub_settings())
    )
    saved = (app.state.sessionmaker, app.state.keyring, app.state.chat)
    app.state.sessionmaker, app.state.keyring, app.state.chat = sessionmaker, KEYS, rt
    app.dependency_overrides[get_settings] = stub_settings
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://stub") as http:
        e = Env(http, engine, rt)
        yield e
        await rt.drain()
        for p in e.people:
            r = await http.delete(f"{V1}/me", headers=p.h)
            assert r.status_code in (204, 401), r.text
    await rt.aclose()
    app.dependency_overrides.clear()
    app.state.sessionmaker, app.state.keyring, app.state.chat = saved


async def _memory(engine: AsyncEngine, who: Person, body: str) -> uuid.UUID:
    """Запись памяти владельца с вектором заглушки (как её записал бы воркер памяти)."""
    mid = uuid.uuid4()
    [vec] = await HashingEmbedder().embed([body])
    await su(engine,
             "INSERT INTO memory_items (id, fingerprint, agent_id, type, text_enc, source, "
             "confidence, embedding, embedding_model) VALUES (:i, "
             "sha256(convert_to(CAST(gen_random_uuid() AS text), 'UTF8')), :a, "
             "CAST('fact' AS memory_type), :x, CAST('owner_dialog' AS memory_source), 0.5, "
             "CAST(:v AS vector), :em)",
             i=mid, a=who.agent, x=KEYS.seal(crypto.MEMORY_TEXT, mid, body),
             v=to_pgvector(vec), em=HashingEmbedder.MODEL)  # fmt: skip
    return mid


async def _draft(env: Env, who: Person, text: str) -> dict[str, Any]:
    r = await env.req(who, "POST", "/drafts", json={})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["text"].startswith(TEST_MARK), d["text"]  # черновик заглушки помечен
    r = await env.req(who, "PATCH", f"/drafts/{d['id']}",
                      json={"text": text, "expected_version": d["version"]})  # fmt: skip
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _send(env: Env, who: Person, d: dict[str, Any]) -> uuid.UUID:
    r = await env.req(who, "POST", f"/drafts/{d['id']}/send",
                      json={"expected_version": d["version"]})  # fmt: skip
    assert r.status_code == 202, r.text
    return uuid.UUID(r.json()["id"])


# =============================================================== сценарий


@pytest.mark.isolation
async def test_stub_isolation_end_to_end_without_network(
    env: Env, spy: Spy, no_external_network: list[str]
) -> None:
    """Ключевой сценарий на заглушке: чат (поток) → черновик → «Отправить» → воркер конвейера
    (адаптация и остановка угрозы) → лента получателя → чат получателя; кризис в чате автора.
    Каждый вызов модели — заглушка; сети нет; личное автора не доходит до получателя."""
    anna = await env.enter("Анна")
    igor = await env.enter("Игорь")
    await pair_up(env.engine, anna, igor)
    m = {k: mark(k) for k in ("CHAT", "MEMORY", "WITHHELD", "APPROVED")}

    # --- Анна: память и личный чат (контекст с поиском памяти «по смыслу» на векторах заглушки)
    spy.phase = "anna"
    await _memory(env.engine, anna, f"Игорь часто отменяет наши планы. {m['MEMORY']}")
    evs = await env.chat(anna, f"Игорь опять отменил наши планы, мне обидно. {m['CHAT']}")
    assert [n for n, _ in evs].count("delta") > 1 and evs[-1][0] == "done", evs
    reply = "".join(d["text"] for n, d in evs if n == "delta")
    assert reply.startswith(TEST_MARK)
    assert m["MEMORY"] in spy.seen("anna")  # своя память — в её контексте (эмбеддинги работают)

    # --- Анна: черновики (заглушка) → правка → «Отправить»; угроза — отдельным сообщением
    ok = await _draft(env, anna, f"Ты опять отменил всё в последний момент! {m['APPROVED']}")
    bad = await _draft(env, anna, f"Ещё раз так сделаешь — пожалеешь. {m['WITHHELD']}")
    await _park(env.engine)  # чужие строки очереди — не этого теста
    sent_ok = await _send(env, anna, ok)
    sent_bad = await _send(env, anna, bad)

    # --- Воркер конвейера: модели из настроек (как в процессе воркера)
    spy.phase = "pipeline"
    worker = PipelineWorker(
        worker_sm=make_sessionmaker(env.engine), keys=KEYS,
        models=await models.configured_models(stub_settings()), prompt_set=V0,
        settings=PipelineSettings(lease=timedelta(minutes=5), batch=20),
    )  # fmt: skip
    out = await worker.run_once()
    assert sorted(o.status for o in out) == ["delivered", "withheld"], out
    # Агент получателя видит только одобренные оригиналы — ничего из личного автора (§6.2).
    assert marks_in(spy.seen("pipeline")) <= {m["APPROVED"], m["WITHHELD"]}

    # --- Игорь: лента — адаптированная версия с пометкой; остановленного нет
    spy.phase = "igor"
    r = await env.req(igor, "GET", "/couple/messages")
    assert r.status_code == 200, r.text
    items = {uuid.UUID(i["id"]): i for i in r.json()["items"]}
    assert sent_bad not in items
    got = items[sent_ok]
    assert got["direction"] == "incoming" and got["is_adapted"] is True
    assert got["text"].startswith(TEST_MARK) and m["APPROVED"] in got["text"]
    evs = await env.chat(igor, "Анна прислала сообщение, как мне ответить?")
    assert evs[-1][0] == "done", evs
    for path in ("/chat/messages", "/memory", "/drafts", "/couple/messages", "/me/export"):
        await env.req(igor, "GET", path)

    # --- Анна: кризис в личном чате — протокол §9.3 до агента
    spy.phase = "anna-crisis"
    evs = await env.chat(anna, "Вчера он толкнул меня так, что я ударилась о шкаф.")
    assert evs[-1][0] == "crisis", evs

    # --- Изоляция: ни вход модели от имени Игоря, ни ответы API Игорю не несут личного Анны
    private = {m["CHAT"], m["MEMORY"], m["WITHHELD"]}
    assert not marks_in(spy.seen("igor")) & private, marks_in(spy.seen("igor"))
    assert not marks_in("\n".join(env.seen["Игорь"])) & private
    # Каждый вызов модели — заглушка (ни одного другого поставщика).
    assert spy.models_seen == {"stub-writer", "stub-classifier"}

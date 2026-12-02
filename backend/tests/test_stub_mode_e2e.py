"""Режим «модель-заглушка» (задача 5.0-stub) сквозь приложение: API (чат потоком, черновик,
«Отправить», лента, память) и настоящие воркеры конвейера, памяти и базы знаний на тестовой БД, модели — из настроек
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
from sqlalchemy import text as sa_text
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
from app.repositories import kb_work
from app.repositories import memory_work as mw
from app.workers.kb import KbSettings, KbWorker
from app.workers.memory import MemoryWorker, WorkerSettings
from app.workers.pipeline import PipelineSettings, PipelineWorker
from tests._isolation_kit import V1, Person, enter, mark, marks_in, pair_up, settings, su
from tests.conftest import TEST_FP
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


# =============================================================== воркеры памяти и БЗ (A6 MINOR-7)


def _only(real: Any, key: Any, wanted: set[Any]) -> Any:
    """Захват задач только этого теста: в общей тестовой БД есть задачи других модулей. Захват
    повторяется, пока не набраны задачи всех ``wanted`` (они могут прийти в разных выдачах) или
    выдача не опустеет; чужие задачи отпускает аренда."""

    async def inner(*a: Any, **kw: Any) -> list[Any]:
        mine: list[Any] = []
        for _ in range(200):
            got = await real(*a, **{**kw, "limit": 100})
            mine += [c for c in got if key(c) in wanted]
            if not got or {key(c) for c in mine} >= wanted:
                break
        return mine

    return inner


async def test_stub_memory_and_kb_workers_end_to_end(
    env: Env,
    spy: Spy,
    sessionmaker: SM,
    no_external_network: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Воркеры памяти и базы знаний на заглушке (критерий 6 карточки 5.0-stub): модели и эмбеддер
    — из настроек (``configured_models``/``configured_embedder``, как в процессах воркеров), сети
    нет. Память: реплики владельца и одобренное сообщение партнёра → записи «[тест]» с векторами
    заглушки; личный чат автора в память получателя не попадает (§6.1, §9.2 п.1). БЗ: документ →
    фрагменты с метками заглушки и векторами ``HashingEmbedder``."""
    anna = await env.enter("Анна")
    igor = await env.enter("Игорь")
    await pair_up(env.engine, anna, igor)
    m = {k: mark(k) for k in ("CHAT", "APPROVED", "KB")}

    # --- Анна: личный чат и одобренное сообщение Игорю (через воркер конвейера)
    spy.phase = "anna"
    # Метки — в начале: запись памяти заглушки — первое предложение реплики.
    await env.chat(anna, f"{m['CHAT']} Игорь опять отменил наши планы, мне обидно.")
    ok = await _draft(env, anna, f"{m['APPROVED']} Ты опять отменил всё в последний момент!")
    await _park(env.engine)
    await _send(env, anna, ok)
    stub = await models.configured_models(stub_settings())
    spy.phase = "pipeline"
    out = await PipelineWorker(
        worker_sm=make_sessionmaker(env.engine), keys=KEYS, models=stub, prompt_set=V0,
        settings=PipelineSettings(lease=timedelta(minutes=5), batch=20),
    ).run_once()  # fmt: skip
    assert [o.status for o in out] == ["delivered"], out
    spy.phase = "igor"
    await env.chat(igor, "Анна прислала сообщение, хочу ответить спокойно.")

    # --- Воркер памяти: модели и эмбеддер — из настроек. Сессии и доставка — «в прошлом»
    # (минимальная пауза сессии в БД — 1 минута).
    ours = {anna.agent, igor.agent}
    users = [anna.uid, igor.uid]
    await su(env.engine, "UPDATE conversation_messages SET created_at = created_at - "
             "interval '10 minutes' WHERE conversation_id IN (SELECT id FROM conversations "
             "WHERE agent_id = ANY(:a))", a=list(ours))  # fmt: skip
    await su(env.engine, "UPDATE partner_messages SET sent_at = sent_at - interval '10 minutes', "
             "delivered_at = delivered_at - interval '10 minutes' WHERE recipient_id = ANY(:u)",
             u=users)  # fmt: skip
    monkeypatch.setattr(mw, "claim_extraction",
                        _only(mw.claim_extraction, lambda c: c.agent_id, ours))  # fmt: skip
    monkeypatch.setattr(mw, "claim_compaction",
                        _only(mw.claim_compaction, lambda c: c.agent_id, ours))  # fmt: skip
    spy.phase = "memory"
    mem = MemoryWorker(
        worker_sm=make_sessionmaker(env.engine), app_sm=sessionmaker, keys=KEYS,
        fingerprints=TEST_FP, models=stub, embedder=models.configured_embedder(stub_settings()),
        settings=WorkerSettings(session_gap=timedelta(minutes=1), lease=timedelta(seconds=2)),
    )  # fmt: skip
    done = await mem.run_once()
    assert [o.kind for o in done].count("extract") >= 2, done  # Анна и Игорь
    assert all(o.status == "done" for o in done if o.kind == "extract"), done

    texts: dict[str, list[str]] = {}
    for who in (anna, igor):
        r = await env.req(who, "GET", "/memory")
        assert r.status_code == 200, r.text
        texts[who.label] = [i["text"] for i in r.json()["items"] if isinstance(i["text"], str)]
        assert texts[who.label], who.label
        assert all(t.startswith(TEST_MARK) for t in texts[who.label]), texts[who.label]
    assert any(m["CHAT"] in t for t in texts["Анна"])  # своя реплика — в своей памяти
    igor_mem = "\n".join(texts["Игорь"])
    assert m["CHAT"] not in igor_mem  # личный чат Анны — не в памяти Игоря
    assert m["APPROVED"] in igor_mem  # одобренное сообщение — да (from_partner)
    rows = await su(env.engine, "SELECT DISTINCT embedding_model FROM memory_items "
                    "WHERE agent_id = ANY(:a)", a=list(ours))  # fmt: skip
    assert {r[0] for r in rows} == {HashingEmbedder.MODEL}
    # Вход модели воркера памяти для Игоря не содержит личного Анны (только одобренное).
    assert m["CHAT"] in spy.seen("memory")  # контроль: реплика Анны — во входе для Анны
    for chunk in spy.inputs.get("memory", []):
        if m["APPROVED"] in chunk and "Анна прислала" in chunk:
            assert m["CHAT"] not in chunk

    # --- Воркер БЗ: метки заглушки и векторы HashingEmbedder
    body = " ".join([
        "Деньги в паре часто становятся темой ссоры, когда партнёры не обсуждают бюджет заранее.",
        "Разговор о деньгах проще начать с общей цели: на что пара хочет копить.",
        f"Выдуманный текст для теста {m['KB']}.",
    ])  # fmt: skip
    async with env.engine.begin() as c:
        await c.execute(sa_text("SET LOCAL ROLE feelings_admin"))
        doc = uuid.UUID(str((await c.execute(
            sa_text("SELECT admin_kb_upload(:t, NULL, 'ННО', 'выдуманный текст для теста', "
                    "'txt', :s)"),
            {"t": f"Выдуманная книга {uuid.uuid4().hex[:6]}", "s": body.encode()},
        )).scalar_one()))  # fmt: skip
    monkeypatch.setattr(kb_work, "claim_index",
                        _only(kb_work.claim_index, lambda c: c.document_id, {doc}))  # fmt: skip
    spy.phase = "kb"
    kb = KbWorker(
        worker_sm=make_sessionmaker(env.engine), models=stub,
        embedder=models.configured_embedder(stub_settings()),
        settings=KbSettings(lease=timedelta(seconds=30), isolate=False),
    )  # fmt: skip
    [indexed] = await kb.run_once()
    assert indexed.status == "indexed" and indexed.chunks >= 1, indexed
    chunks = await su(env.engine, "SELECT topic_tags, embedding_model FROM kb_chunks "
                      "WHERE document_id = :d", d=doc)  # fmt: skip
    assert chunks and all(r[1] == HashingEmbedder.MODEL for r in chunks)
    assert any("деньги" in list(r[0]) for r in chunks), chunks
    assert m["KB"] in spy.seen("kb")  # метки ставила заглушка (вход — фрагменты документа)
    assert spy.models_seen == {"stub-writer", "stub-classifier"}

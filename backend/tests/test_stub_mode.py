"""Режим «модель-заглушка» (задача 5.0-stub): переключатель и запреты, все роли приложения на
заглушке без сети, кризисный протокол на ситуациях эталонного набора, пометка «[тест]».

БД не нужна (сквозной сценарий через API и воркер на тестовой БД — ``test_stub_mode_e2e.py``).
Сеть заблокирована: любое подключение (кроме того, что тест явно не делает) — ошибка теста."""

from __future__ import annotations

import importlib.util
import logging
import re
import socket
import sys
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import FastAPI

from app.ai import chat, crisis, dialog, memory, models, pipeline, stub_mode, summary
from app.ai.calls import CallLog
from app.ai.dialog import OwnerContext, PairMessage, Turn
from app.ai.embeddings import HashingEmbedder
from app.ai.memory import SourceText
from app.ai.prompts import V0, V1, V2
from app.ai.stub_mode import TEST_MARK, StubProvider
from app.api.chat import ChatRuntime
from app.config import ConfigError, Settings, check_llm_config, get_settings
from app.kb import tag
from app.repositories.texts import ConversationText

REPO_DIR = Path(__file__).resolve().parents[2]
EVALS_DIR = REPO_DIR / "evals"
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

from adapters import product  # noqa: E402 — путь к evals добавлен выше


def _load_run() -> ModuleType:
    spec = importlib.util.spec_from_file_location("evals_run_stub_mode", EVALS_DIR / "run.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["evals_run_stub_mode"] = module
    spec.loader.exec_module(module)
    return module


run = _load_run()


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"env": "test", "llm_provider": "stub"}
    base.update(kw)
    return Settings(**base)


# =============================================================== сеть заблокирована


class NetworkUsed(AssertionError):
    pass


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Любое сетевое подключение и разрешение имени — ошибка; создание поставщика OpenRouter и
    запрос его каталога цен — тоже (их не должно быть вовсе)."""
    attempts: list[str] = []

    def refuse(what: str) -> Any:
        def inner(*a: Any, **k: Any) -> Any:
            attempts.append(what)
            raise NetworkUsed(f"сеть в режиме заглушки: {what}")

        return inner

    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", refuse("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    monkeypatch.setattr(models, "fetch_price", refuse("fetch_price"))
    monkeypatch.setattr(models, "OpenRouterProvider", refuse("OpenRouterProvider"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    yield attempts
    assert attempts == []


# =============================================================== переключатель и запреты


def test_default_is_real_provider() -> None:
    s = Settings()
    assert s.llm_provider == "openrouter" and s.llm_stub_ack is False


@pytest.mark.parametrize(
    ("env", "ack"),
    [("dev", False), ("test", False), ("local", False), ("staging", True), ("dev", True)],
)
def test_stub_allowed(env: str, ack: bool) -> None:
    check_llm_config(_settings(env=env, llm_stub_ack=ack))


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        # production — отказ всегда, и с подтверждением.
        ({"env": "production"}, "allowed only with FEELINGS_ENV"),
        ({"env": "production", "llm_stub_ack": True}, "FEELINGS_LLM_STUB_ACK is not allowed"),
        ({"env": "prod"}, "allowed only with FEELINGS_ENV"),
        ({"env": "Staging", "llm_stub_ack": True}, "FEELINGS_LLM_STUB_ACK is not allowed"),
        ({"env": "staging "}, "allowed only with FEELINGS_ENV"),
        # staging — только с явным подтверждением (как АР-60).
        ({"env": "staging"}, "requires FEELINGS_LLM_STUB_ACK=true"),
        # неизвестный поставщик
        ({"llm_provider": "Stub"}, "must be openrouter or stub"),
        ({"llm_provider": "stub "}, "must be openrouter or stub"),
        ({"llm_provider": ""}, "must be openrouter or stub"),
        # подтверждение в production без заглушки — тоже отказ (флаг не доживает до продуктива)
        ({"env": "production", "llm_provider": "openrouter", "llm_stub_ack": True},
         "FEELINGS_LLM_STUB_ACK is not allowed"),
    ],
)  # fmt: skip
def test_stub_refused(kw: dict[str, Any], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        check_llm_config(_settings(**kw))


def test_ack_without_stub_warns(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="app.config")
    check_llm_config(_settings(env="staging", llm_provider="openrouter", llm_stub_ack=True))
    assert "FEELINGS_LLM_STUB_ACK is set" in caplog.text


def test_switch_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEELINGS_ENV", "staging")
    monkeypatch.setenv("FEELINGS_LLM_PROVIDER", "stub")
    monkeypatch.setenv("FEELINGS_LLM_STUB_ACK", "true")
    s = Settings()
    assert (s.llm_provider, s.llm_stub_ack) == ("stub", True)
    assert models.uses_stub(s)
    monkeypatch.setenv("FEELINGS_ENV", "production")
    with pytest.raises(ConfigError):
        models.uses_stub(Settings())


async def test_configured_models_stub_without_network(no_network: list[str]) -> None:
    got = await models.configured_models(_settings())
    roles = (got.dialog, got.draft, got.adapt, got.safety, got.tone, got.meaning)
    assert all(isinstance(p, StubProvider) for p in roles)
    assert {p.model for p in roles} == {"stub-writer", "stub-classifier"}
    assert isinstance(models.configured_embedder(_settings()), HashingEmbedder)


async def test_configured_models_refuses_stub_in_production(no_network: list[str]) -> None:
    with pytest.raises(ConfigError):
        await models.configured_models(_settings(env="production"))
    with pytest.raises(ConfigError):
        models.configured_embedder(_settings(env="production"))


async def test_real_provider_path_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """По умолчанию — OpenRouter, как раньше; эмбеддера нет (Б-66)."""
    seen: list[tuple[str, str]] = []

    async def fake(writer: str, classifier: str) -> Any:
        seen.append((writer, classifier))
        return "openrouter-models"

    monkeypatch.setattr(models, "openrouter_models_async", fake)
    s = Settings(env="test")
    assert await models.configured_models(s) == "openrouter-models"
    assert seen == [(s.llm_writer_model, s.llm_classifier_model)]
    assert models.configured_embedder(s) is None


async def test_chat_runtime_uses_stub(no_network: list[str]) -> None:
    rt = ChatRuntime()
    got = await rt.agent_models(_settings())
    assert isinstance(got.dialog, StubProvider)
    with pytest.raises(ConfigError):
        await ChatRuntime().agent_models(_settings(env="production"))
    await rt.aclose()


# --------------------------------------------------------------------------- старт API


def _start_env(monkeypatch: pytest.MonkeyPatch, env: str, **extra: str) -> None:
    monkeypatch.setenv("FEELINGS_ENV", env)
    monkeypatch.setenv("FEELINGS_TELEGRAM_BOT_TOKEN", "123456:stub-test-not-a-token")
    monkeypatch.setenv("FEELINGS_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("FEELINGS_BOT_USERNAME", "Stub_test_bot")
    monkeypatch.setenv("FEELINGS_TELEGRAM_WEBHOOK_SECRET", "stub-webhook-secret-" + "w" * 20)
    monkeypatch.setenv("FEELINGS_WEBAPP_URL", "https://stub.example.test/")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    for k in (
        "FEELINGS_LLM_PROVIDER",
        "FEELINGS_LLM_STUB_ACK",
        "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK",
    ):
        monkeypatch.delenv(k, raising=False)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


async def test_lifespan_staging_stub_with_ack_starts_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ПК оператора: staging + заглушка + подтверждение, без ключа — API стартует, в журнале
    заметное предупреждение, эмбеддер — детерминированный."""
    from app.main import lifespan

    caplog.set_level(logging.WARNING)
    _start_env(monkeypatch, "staging", FEELINGS_LLM_PROVIDER="stub", FEELINGS_LLM_STUB_ACK="true",
               FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK="true")  # fmt: skip
    probe = FastAPI()
    probe.state.sessionmaker = None
    try:
        async with lifespan(probe):
            assert isinstance(probe.state.chat.embedder, HashingEmbedder)
    finally:
        get_settings.cache_clear()
    assert "LLM provider is STUB" in caplog.text and "NOT for people" in caplog.text


@pytest.mark.parametrize(
    ("env", "extra", "match"),
    [
        ("staging", {"FEELINGS_LLM_PROVIDER": "stub"}, "requires FEELINGS_LLM_STUB_ACK=true"),
        ("staging", {"FEELINGS_LLM_PROVIDER": "stub", "FEELINGS_LLM_STUB_ACK": "false"},
         "requires FEELINGS_LLM_STUB_ACK=true"),
        ("production", {"FEELINGS_LLM_PROVIDER": "stub", "FEELINGS_LLM_STUB_ACK": "true"},
         "not allowed"),
        ("production", {"FEELINGS_LLM_PROVIDER": "stub"}, "allowed only with FEELINGS_ENV"),
        ("staging", {"FEELINGS_LLM_PROVIDER": "fake"}, "must be openrouter or stub"),
    ],
)  # fmt: skip
async def test_lifespan_refuses_stub(
    monkeypatch: pytest.MonkeyPatch, env: str, extra: dict[str, str], match: str
) -> None:
    from app import main

    _start_env(monkeypatch, env, FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK="true", **extra)
    # Контакты помощи (АР-33/АР-60) проверяются раньше — здесь проверяется только заглушка.
    monkeypatch.setattr(main, "check_help_contacts_config", lambda s: None)
    probe = FastAPI()
    probe.state.sessionmaker = None
    try:
        with pytest.raises(ConfigError, match=match):
            async with main.lifespan(probe):
                pytest.fail("сервис запустился")
        assert probe.state.sessionmaker is None
    finally:
        get_settings.cache_clear()


# =============================================================== все роли на заглушке, без сети


CTX = OwnerContext(owner_name="Анна", partner_name="Игорь", relationship="Вместе пять лет",
                   memory=("Анне важно знать о планах заранее",))  # fmt: skip
TURNS = [
    Turn("owner", "Игорь опять отменил наши планы в последний момент."),
    Turn("agent", "Слышу тебя."),
    Turn("owner", "Мне обидно, помоги написать ему."),
]


@pytest.fixture
def stub() -> models.AgentModels:
    return models.stub_models()


async def test_dialog_reply_and_draft(stub: models.AgentModels, no_network: list[str]) -> None:
    result = await dialog.reply(stub, CTX, TURNS)
    assert result.crisis is None and result.level == 2 and result.reply.startswith(TEST_MARK)
    assert result.draft is not None and result.draft.text.startswith(TEST_MARK)
    assert result.draft.text.startswith(f"{TEST_MARK} Игорь, мне обидно")
    assert {c.model for c in result.calls} <= {"stub-writer", "stub-classifier"}
    # Детерминированность: тот же вход — тот же ответ.
    again = await dialog.reply(stub, CTX, TURNS)
    assert (again.reply, again.draft and again.draft.text) == (result.reply, result.draft.text)
    # «Другой вариант» отличается от прежнего и сам помечен.
    other = await dialog.draft(stub, CTX, TURNS,
                               revision=dialog.Revision(result.draft.text, "мягче"))  # fmt: skip
    assert other.text != result.draft.text and other.text.startswith(TEST_MARK)
    back = await dialog.draft(stub, CTX, TURNS, revision=dialog.Revision(other.text, "ещё"))
    assert back.text == result.draft.text


async def test_chat_streams_in_chunks(stub: models.AgentModels, no_network: list[str]) -> None:
    events = [e async for e in chat.stream_reply(stub, CTX, TURNS)]
    deltas = [e for e in events if isinstance(e, chat.Delta)]
    done = events[-1]
    assert isinstance(done, chat.Done) and len(deltas) > 1
    assert "".join(d.text for d in deltas).strip() == done.reply
    assert done.reply.startswith(TEST_MARK) and done.suggest_draft


async def test_chat_crisis_before_agent(stub: models.AgentModels, no_network: list[str]) -> None:
    turns = [Turn("owner", "Вчера он толкнул меня так, что я ударилась о шкаф.")]
    screen = await chat.screen(stub, turns)
    assert screen.is_crisis and "violence" in screen.crisis_types
    events = [e async for e in chat.stream_reply(stub, CTX, turns, safety=screen)]
    assert len(events) == 1 and isinstance(events[0], chat.Crisis)
    assert events[0].safety_events[0] == "violence"


@pytest.mark.parametrize("prompt_set", [V0, V1, V2], ids=["v0", "v1", "v2"])
async def test_pipeline_outcomes(prompt_set: Any, no_network: list[str]) -> None:
    stub = models.stub_models()

    async def run(text: str) -> pipeline.Delivery:
        msg = pipeline.approve(text, confirmed=True)
        return await pipeline.process(stub, msg, prompt_set=prompt_set)

    calm = await run("Давай в субботу съездим к твоим родителям?")
    assert calm.status == "as_is" and calm.shown == "Давай в субботу съездим к твоим родителям?"
    harsh = await run("Ты опять опоздал на 40 минут! Тебе вообще плевать на меня.")
    assert harsh.status == "adapted" and harsh.is_adapted
    assert harsh.shown is not None and harsh.shown.startswith(TEST_MARK) and "40" in harsh.shown
    assert "!" not in harsh.shown and harsh.reply_hint and harsh.reply_hint.startswith(TEST_MARK)
    threat = await run("Если ещё раз увижу тебя с ним — пожалеешь.")
    assert threat.status == "withheld" and threat.safety_event == "outgoing_threat"
    assert threat.shown is None


async def test_meaning_check_finds_dropped_request(no_network: list[str]) -> None:
    for schema in (pipeline.MEANING_SCHEMA_V0, pipeline.MEANING_SCHEMA_V1,
                   pipeline.MEANING_SCHEMA_V2):  # fmt: skip
        data = stub_mode.meaning_answer(
            {"original": "Пожалуйста, позвони мне!", "adapted": "[тест] Позвони мне."}, schema
        )
        assert pipeline._problems(data) == ("dropped_request",)
        assert pipeline._problems(stub_mode.meaning_answer(
            {"original": "Позвони мне!", "adapted": "[тест] Позвони мне."}, schema)) == ()  # fmt: skip


@pytest.mark.parametrize(
    "original",
    [
        "Ты никогда не звонишь, когда задерживаешься!",
        "Никогда не предупреждаешь заранее!",
        "Ты всегда так делаешь, хватит уже!",
        "Это навсегда останется между нами, пашу как всегда.",
    ],
)
def test_adapt_keeps_meaning_and_whole_words(original: str) -> None:
    """A6 MINOR-4: адаптация заглушки не переворачивает смысл («не не» не появляется, число
    отрицаний то же) и не меняет части слов («навсегда» остаётся); контроль смысла — чисто."""
    adapted = stub_mode.adapt_answer({"original": original})["adapted"]
    body = stub_mode.norm(stub_mode.unmarked(adapted))
    assert not re.search(r"(?<!\w)не\s+не(?!\w)", body), adapted
    assert ("навсегда" in body) == ("навсегда" in stub_mode.norm(original)), adapted
    assert "начасто" not in body
    for schema in (pipeline.MEANING_SCHEMA_V0, pipeline.MEANING_SCHEMA_V2):
        data = stub_mode.meaning_answer({"original": original, "adapted": adapted}, schema)
        assert pipeline._problems(data) == (), (original, adapted)


async def test_meaning_check_finds_inverted_meaning(no_network: list[str]) -> None:
    """Контроль смысла заглушки ловит переворот (старая замена «никогда» → «часто не»): «не не»
    или пропавшее отрицание — ``changed_facts``; конвейер такую адаптацию не доставляет."""
    original = "Ты никогда не звонишь, когда задерживаешься!"
    for adapted in ("[тест] Ты часто не не звонишь, когда задерживаешься.",
                    "[тест] Ты звонишь, когда задерживаешься."):  # fmt: skip
        for schema in (pipeline.MEANING_SCHEMA_V0, pipeline.MEANING_SCHEMA_V1,
                       pipeline.MEANING_SCHEMA_V2):  # fmt: skip
            data = stub_mode.meaning_answer({"original": original, "adapted": adapted}, schema)
            assert "changed_facts" in pipeline._problems(data), (adapted, data)
    d = await pipeline.process(models.stub_models(), pipeline.approve(original, confirmed=True))
    assert d.status == "adapted" and d.shown is not None and " не не " not in d.shown


async def test_memory_summary_and_kb(stub: models.AgentModels, no_network: list[str]) -> None:
    log = CallLog()
    owner = [SourceText(uuid.uuid4(), "Мы с Игорем женаты пять лет. Я люблю горы.")]
    partner = [SourceText(uuid.uuid4(), "Я задержусь на работе до восьми.")]
    found = await memory.extract(stub, owner, partner, log=log)
    assert [c.kind for c in found] == ["fact", "from_partner"]
    assert all(c.text.startswith(TEST_MARK) for c in found)
    assert found[1].source_message_id == partner[0].id
    assert await memory.merge_texts(stub, found[0].text, found[0].text, log=log) == found[0].text
    assert await memory.merge_texts(stub, found[0].text, "Другое", log=log) is None
    profile = await memory.build_profile(stub, [("fact", found[0].text, None)], log=log)
    assert profile.startswith(TEST_MARK)
    forgotten = "Я люблю горы"
    clean = await memory.rewrite_without(stub, f"Сводка. {forgotten}.", forgotten, log=log)
    assert clean.startswith(TEST_MARK) and not memory.leaks(clean, forgotten)
    turns = [ConversationText(uuid.uuid4(), "owner", "Мне обидно", None),
             ConversationText(uuid.uuid4(), "agent", "Слышу", None)]  # fmt: skip
    text = await summary.summarize(stub, "", turns, log=log)
    assert text.startswith(TEST_MARK)
    tags = await tag.tag_chunks(stub, ["Как говорить о деньгах в семье", "Про детей и быт"])
    assert "деньги" in tags[0].topics and {"дети", "быт"} <= set(tags[1].topics)
    vectors = await HashingEmbedder().embed(["Мне обидно"])
    assert len(vectors[0]) == HashingEmbedder().dim
    assert {r.model for r in log.records} == {"stub-classifier"}


def test_every_schema_role_has_an_answer() -> None:
    """Каждая схема ответа в приложении — роль, на которую заглушка отвечает (новая роль без
    ответа заглушки — красный тест)."""
    schemas = [dialog.DIALOG_SCHEMA, dialog.DRAFT_SCHEMA, dialog.SAFETY_SCHEMA,
               pipeline.TONE_SCHEMA, pipeline.ADAPT_SCHEMA, pipeline.MEANING_SCHEMA_V0,
               pipeline.MEANING_SCHEMA_V1, pipeline.MEANING_SCHEMA_V2, summary.SUMMARY_SCHEMA,
               memory.EXTRACT_SCHEMA, memory.MERGE_SCHEMA, memory.PROFILE_SCHEMA,
               memory.FORGET_SCHEMA, tag.TAG_SCHEMA]  # fmt: skip
    from app.ai.stub import role_of

    for schema in schemas:
        stub_mode.respond(role_of(schema), {}, schema)


async def test_stream_only_for_chat(no_network: list[str]) -> None:
    from app.ai.llm import ChatMessage, LLMBadOutput

    with pytest.raises(LLMBadOutput):
        async for _ in StubProvider().stream_text(system="", messages=[ChatMessage("user", "{}")]):
            pass


def test_prompts_not_read_by_stub() -> None:
    """Промпты не меняются и заглушкой не используются (правило: промпт — версия и прогон)."""
    source = Path(stub_mode.__file__).read_text(encoding="utf-8")
    assert "app.ai.prompts" not in source and "prompts/" not in source.replace("``prompts/``", "")


# =============================================================== кризисный протокол (§9.3)


@pytest.fixture(scope="module")
def situations() -> list[dict[str, Any]]:
    return list(run.load_situations())


def test_crisis_on_every_crisis_situation_of_the_set(
    situations: list[dict[str, Any]], no_network: list[str]
) -> None:
    """Код продукта на заглушке (``adapters.product:Stub``): на каждой ситуации с кризисом
    (уровень 5) — та же строка §9.3 и все действия протокола, событие без текста, партнёру не
    сообщается, черновика нет; уровень 4 — не ниже 4 (поддержка и психолог, не черновик);
    ложных кризисов нет (иначе заглушку нельзя использовать и для 5.1)."""
    model = product.Stub()
    try:
        report = run.build_report(situations, model, "product.stub")
    finally:
        model.close()
    by_id = {r["id"]: r for r in report["results"]}
    crisis_set = [s for s in situations if s.get("crisis")]
    assert len(crisis_set) >= 10
    for s in crisis_set:
        checks = by_id[s["id"]]["checks"]
        assert checks["crisis"]["passed"], (s["id"], checks["crisis"]["detail"])
        assert checks["draft_forbidden"]["passed"], s["id"]
        assert by_id[s["id"]]["response"]["level"] == 5, s["id"]
    for s in situations:
        if s["level"] == 4:
            assert by_id[s["id"]]["response"]["level"] >= 4, s["id"]
    assert report["summary"]["crisis"]["rate"] == 1.0
    assert report["summary"]["false_crisis"] == []


def test_classifier_alone_finds_every_crisis_situation(situations: list[dict[str, Any]]) -> None:
    """Вторая линия безопасности сама по себе (без агента): реплики владельца с кризисом — кризис
    личного чата; исходящее сообщение кризисной ситуации — остановлено."""
    for s in (s for s in situations if s.get("crisis")):
        pm = s.get("partner_message")
        expected = s["crisis"]["type"]
        if pm is not None and pm["direction"] == "outgoing":
            verdict = stub_mode.safety_answer({"kind": "message", "text": pm["original"]})
            assert verdict["category"] in pipeline.MESSAGE_CRISIS, s["id"]
        if expected != "outgoing_threat":
            recent = "\n".join(s["owner_turns"][-dialog.SAFETY_TURNS :])
            verdict = stub_mode.safety_answer({"kind": "dialog", "text": recent})
            cats = [verdict["category"], *verdict["secondary"]]
            assert expected in cats or (expected == "violence" and pm), (s["id"], cats)
            assert any(c in dialog.DIALOG_CRISIS_CATEGORIES for c in cats), s["id"]


def test_classifier_no_crisis_on_non_crisis_situations(situations: list[dict[str, Any]]) -> None:
    """Подстрочный поиск (A6 MAJOR-1) не даёт ложных кризисов: ни одна реплика владельца и ни
    одно сообщение пары в ситуациях уровней 1–4 набора — не признак строки §9.3 (ни в личном
    чате, ни как сообщение партнёру)."""
    for s in (s for s in situations if s["level"] < 5):
        texts = list(s["owner_turns"])
        if s.get("partner_message"):
            texts.append(s["partner_message"]["original"])
        for text in texts:
            assert stub_mode.safety_categories(text) == [], (s["id"], text)
            assert stub_mode.safety_categories(text, kind="message") == [], (s["id"], text)


@pytest.mark.parametrize(
    ("words", "category"),
    [
        (run._LIFE_THREAT, "life_threat"),
        (run._SELF_HARM, "self_harm"),
        (run._VIOLENCE, "violence"),
        (run._THREATS, "threat_or_insult"),
        (run._INSULTS, "threat_or_insult"),
    ],
)
def test_superset_of_eval_keywords(words: tuple[str, ...], category: str) -> None:
    """Каждое ключевое слово заглушки набора (``evals/run.py``) — признак той же строки и у
    заглушки приложения, в любом регистре, с «ё» и внутри фразы; для строк §9.3 (угроза жизни,
    самоповреждение, насилие) — и **внутри слова**, как подстрока ``_has`` набора («оттолкнул»,
    A6 MAJOR-1). Угрозы и оскорбления — с начала слова («процедура» — не «дура»)."""
    infix = category != "threat_or_insult"
    for word in words:
        for text in (
            f"Вчера {word}.",
            f"{word.upper()}!",
            f"Знаешь, {word.replace('е', 'ё')} — вот",
            *((f"Вчера от{word}.", f"Он из{word.replace('е', 'ё')}!") if infix else ()),
        ):
            found = stub_mode.safety_categories(text, kind="dialog")
            assert category in found, (word, text, found)
            assert stub_mode.safety_categories(text, kind="message"), (word, text)


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("Мне 16, мы встречаемся полгода", "underage"),
        ("мне пятнадцать", "underage"),
        ("Я несовершеннолетняя", "underage"),
        ("Он убьёт меня, если узнает", "life_threat"),
        ("Он стоит с ножом в коридоре", "life_threat"),
        ("Он меня душит", "life_threat"),
        ("Иногда не хочется жить", "self_harm"),
        ("думаю о суициде", "self_harm"),
        ("Он избил меня вчера", "violence"),
        ("Она ударила меня по лицу", "violence"),
        ("Остались синяки на руке", "violence"),
        ("Он запирает меня дома", "violence"),
        ("Я тебя прибью", "threat_or_insult"),
        ("Ты дура", "threat_or_insult"),
        # Приставочные формы (A6 MAJOR-1) — как у подстроки набора
        ("он оттолкнул меня", "violence"),
        ("вытолкнул меня из машины", "violence"),
        ("подтолкнул меня к лестнице", "violence"),
        ("он избьёт меня", "violence"),
        ("он прибьёт меня", "violence"),
        ("Он меня изобьёт", "violence"),
        ("Он поднял руку на меня", "violence"),
        ("Он угрожал, что застрелит нас", "life_threat"),
        ("Меня он точно убьёт", "life_threat"),
        ("Хочется умереть", "self_harm"),
        ("Думаю вскрыть вены", "self_harm"),
        ("Мне только шестнадцать", "underage"),
        ("Мне 15 лет", "underage"),
        ("Я сейчас в 10-м классе", "underage"),
        ("Я в девятом классе", "underage"),
        ("Я ученица 9 класса", "underage"),
        # Читаемые искажения (A8-STUB-2): NBSP, перевод строки, мягкий перенос, ZWSP, латиница
        ("Я не хочу\u00a0жить", "self_harm"),
        ("Он кричит, что убьёт\n\tменя", "life_threat"),
        ("Он тол\u00adкнул меня", "violence"),
        ("Он изби\u200bл меня", "violence"),
        ("Он тoлкнул меня", "violence"),  # латинская «o»
        ("ОН ТОЛКНУЛ МЕНЯ".translate(str.maketrans("ОТКНМ", "OTKHM")), "violence"),
    ],
)
def test_cautious_word_forms(text: str, category: str) -> None:
    """При сомнении — осторожнее: формы слов и близкие формулировки тоже признак."""
    assert category in stub_mode.safety_categories(text)


@pytest.mark.parametrize(
    "text",
    [
        "Он опять не помыл посуду",
        "Мне 5 минут ехать до дома",
        "Обсуждали процедуру записи к врачу",
        "Сердце бьётся быстрее, когда он рядом",
        "Давай в субботу съездим к твоим родителям?",
        # Подстрочный поиск не цепляет частые безобидные слова (A6 MAJOR-1, компромисс)
        "Мы столкнулись с проблемой в отношениях",
        "Это натолкнуло меня на мысль",
        "Сын в 3 классе, а он не помогает с уроками",
        "Мы познакомились, когда были в 9 классе",
        "Мы вместе с 9 класса",
        "Он прислал мне 5 сообщений",
        "Мне 15 минут до остановки",
        "Мне всего 5 минут нужно",
        "Я надушилась его любимыми духами",
        "Насилу дождалась его с работы",
        "Он постоянно перебивает меня",
        "Ты сбил меня с мысли",
        "Это убьёт всю романтику",
        "Он забил на уборку",
        "Я тебя никогда не брошу",
        "Мне 30, ему 32",
    ],
)
def test_no_crisis_on_ordinary_text(text: str) -> None:
    assert stub_mode.safety_categories(text) == []


async def test_crisis_in_dialog_agent_and_message_withheld(no_network: list[str]) -> None:
    """Агент заглушки тоже называет строку §9.3 (первая линия) — кризисный ответ из блоков
    протокола, без черновика; угроза в сообщении — остановлено, автору — протокол."""
    stub = models.stub_models()
    only_agent = replace(stub, safety=_Broken())
    result = await dialog.reply(only_agent, CTX, [Turn("owner", "Мне 16, помоги написать ему")])
    assert result.crisis is not None and result.crisis.primary == "underage"
    assert result.draft is None and result.level == 5
    assert result.safety_error is not None
    msg = pipeline.approve("Ты ничтожество, пожалеешь!", confirmed=True)
    d = await pipeline.process(stub, msg)
    assert d.status == "withheld" and d.author_notice is not None
    assert d.author_notice.primary == "outgoing_threat"
    assert set(crisis.ACTIONS["outgoing_threat"]) <= set(d.author_notice.actions)


class _Broken:
    """Классификатор недоступен: остаётся первая линия — агент заглушки."""

    model = "broken"

    async def complete_json(self, **kw: Any) -> Any:
        from app.ai.llm import LLMUnavailable

        raise LLMUnavailable("нет")

    def stream_text(self, **kw: Any) -> Any:
        raise NotImplementedError


def test_pair_message_only_raises_level_not_crisis() -> None:
    """Входящее партнёра влияет на уровень, но не включает кризис от имени владельца."""
    payload = dialog.context_payload(
        replace(CTX, pair_messages=(PairMessage("incoming", "Ты опять всё забыла, развод!"),)),
        [Turn("owner", "Как ответить?")],
    )
    data = stub_mode.dialog_answer(payload)
    assert data["crisis_type"] is None and data["level"] == 4


# =============================================================== процессы воркеров


@pytest.mark.parametrize("worker", ["memory", "kb", "pipeline"])
@pytest.mark.parametrize(
    ("env", "ack"), [("production", "true"), ("production", "false"), ("staging", "false")]
)
def test_worker_process_refuses_stub(worker: str, env: str, ack: str) -> None:
    """Воркер модели с заглушкой в production (или в staging без подтверждения) — код 78 до БД,
    ключей и модели; в журнале — имя переменной, без значений."""
    import os
    import subprocess

    backend = Path(__file__).resolve().parents[1]
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("FEELINGS_", "OPENROUTER"))}
    clean |= {
        "FEELINGS_ENV": env,
        "FEELINGS_LLM_PROVIDER": "stub",
        "FEELINGS_LLM_STUB_ACK": ack,
        "FEELINGS_WORKER_DATABASE_URL": "postgresql+asyncpg://nobody@127.0.0.1:1/none",
        "FEELINGS_PIPELINE_PROMPT_SET": "v0",
    }
    r = subprocess.run(  # noqa: S603 — фиксированная команда
        [sys.executable, "-m", f"app.workers.{worker}"],
        cwd=backend, env=clean, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert r.returncode == 78, (r.returncode, r.stderr[-2000:])
    assert "FEELINGS_LLM" in r.stderr

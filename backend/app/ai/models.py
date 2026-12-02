"""Модели по ролям агента (задача 0.5; гипотеза АР-19 — окончательный выбор после психолога).

Диалог, черновик и адаптация — Sonnet 5.5; классификаторы безопасности, тона и смысла —
Haiku 5.5. Работа с моделью — только через слой ``app.ai.llm`` (ТЗ §10)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, fields, replace

from app.ai.embeddings import Embedder, HashingEmbedder
from app.ai.llm import FallbackProvider, LLMProvider, OpenRouterProvider, fetch_price
from app.ai.llm.pseudonyms import Names, with_names
from app.config import LLM_STUB, Settings, check_llm_config

logger = logging.getLogger(__name__)

# Идентификаторы OpenRouter — как в сравнении моделей 0.4b (АР-22).
OPENROUTER_SONNET = "anthropic/claude-sonnet-5.5"
OPENROUTER_HAIKU = "anthropic/claude-haiku-5.5"


@dataclass(frozen=True)
class AgentModels:
    """Поставщик модели для каждой роли."""

    dialog: LLMProvider
    draft: LLMProvider
    adapt: LLMProvider
    safety: LLMProvider
    tone: LLMProvider
    meaning: LLMProvider
    # Сжатие истории чата (2.1, ``summary.v0``); ``None`` — модель классификатора (``safety``).
    summary: LLMProvider | None = None

    def masked(self, names: Names | None) -> AgentModels:
        """Те же модели, но имена ``names`` до модели не доходят: во входе — псевдонимы, в ответе
        — снова имена (АР-62 п.1, ``app.ai.llm.pseudonyms``). Прежняя замена снимается (вызов с
        уже заменёнными моделями не оборачивает дважды); пустые ``names`` — модели без замены."""
        changes = {
            f.name: with_names(value, names)
            for f in fields(self)
            if (value := getattr(self, f.name)) is not None
        }
        return replace(self, **changes)

    @classmethod
    def single(cls, provider: LLMProvider) -> AgentModels:
        """Одна модель на все роли (тесты, заглушка)."""
        return cls(provider, provider, provider, provider, provider, provider)

    @classmethod
    def split(cls, writer: LLMProvider, classifier: LLMProvider) -> AgentModels:
        """Гипотеза АР-19: ``writer`` — диалог, черновик, адаптация; ``classifier`` —
        безопасность, тон, контроль смысла."""
        return cls(
            dialog=writer,
            draft=writer,
            adapt=writer,
            safety=classifier,
            tone=classifier,
            meaning=classifier,
        )


async def openrouter_models_async(
    writer: str = OPENROUTER_SONNET,
    classifier: str = OPENROUTER_HAIKU,
    *,
    with_fallback: bool = True,
) -> AgentModels:
    """Модели через OpenRouter (ключ — ``OPENROUTER_API_KEY``; без него — ``LLMConfigError`` до
    сетевого запроса). Прайс берётся из каталога: без цены расходы не считаются как $0.
    ``with_fallback`` — резерв на недоступность: писатель ↔ классификатор (отказ модели на
    резерв не уходит, АР-20). Асинхронный вариант — для сервера с запущенным циклом (3.2)."""
    OpenRouterProvider(writer)  # ключ проверяется до запроса каталога
    w_price, c_price = await asyncio.gather(fetch_price(writer), fetch_price(classifier))
    w = OpenRouterProvider(writer, price=w_price)
    c = OpenRouterProvider(classifier, price=c_price)
    if not with_fallback:
        return AgentModels.split(w, c)
    return AgentModels.split(FallbackProvider(w, c), FallbackProvider(c, w))


def openrouter_models(
    writer: str = OPENROUTER_SONNET,
    classifier: str = OPENROUTER_HAIKU,
    *,
    with_fallback: bool = True,
) -> AgentModels:
    """Синхронный вариант ``openrouter_models_async`` — для консоли и прогона набора (вне цикла
    событий; внутри запущенного цикла — ``RuntimeError``, нужен асинхронный вариант)."""
    return asyncio.run(openrouter_models_async(writer, classifier, with_fallback=with_fallback))


# --------------------------------------------------------------------------- выбор поставщика


def stub_models() -> AgentModels:
    """Модель-заглушка (задача 5.0-stub, ``app.ai.stub_mode``): без сети и без ключа."""
    from app.ai.stub_mode import stub_providers

    writer, classifier = stub_providers()
    return AgentModels.split(writer, classifier)


def uses_stub(settings: Settings) -> bool:
    """``FEELINGS_LLM_PROVIDER=stub`` — после проверки окружения (``ConfigError`` в production)."""
    check_llm_config(settings)
    return settings.llm_provider == LLM_STUB


STUB_WARNING = (
    "LLM provider is STUB (FEELINGS_LLM_PROVIDER=stub): answers are test placeholders marked "
    "[тест], the safety classifier is keyword rules, not a model — interface check by the "
    "operator only, NOT for people (task 5.0-stub, docs/LOCAL.md)"
)


def warn_if_stub(settings: Settings) -> bool:
    """Заметное предупреждение в журнале при старте процесса с заглушкой; ``True`` — заглушка."""
    if not uses_stub(settings):
        return False
    banner = "#" * 78
    logger.warning("%s\n%s\n%s", banner, STUB_WARNING, banner)
    return True


async def configured_models(settings: Settings) -> AgentModels:
    """Модели по настройкам — единая точка для API и воркеров: ``openrouter`` (по умолчанию) или
    заглушка ``stub`` (только dev/test/local/staging; иначе ``ConfigError``). В режиме заглушки
    сеть не используется (каталог цен OpenRouter тоже не запрашивается)."""
    if warn_if_stub(settings):
        return stub_models()
    return await openrouter_models_async(settings.llm_writer_model, settings.llm_classifier_model)


def configured_embedder(settings: Settings) -> Embedder | None:
    """Эмбеддер по настройкам: у заглушки — детерминированный ``HashingEmbedder`` (поиск памяти и
    базы знаний «по смыслу» работает); у настоящего поставщика модель эмбеддингов ещё не выбрана
    (Б-66) — ``None``, память по свежести."""
    return HashingEmbedder() if uses_stub(settings) else None

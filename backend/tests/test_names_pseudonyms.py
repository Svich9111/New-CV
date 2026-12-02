"""Псевдонимы имён в запросах к модели (АР-62 п.1; ревью безопасности 5.3 MAJOR-2; карточка
``docs/tasks/5.3-names.md``). Модель — заглушка ``app.ai.stub_mode`` под перехватчиком запросов
поставщика; имена и данные выдуманные.

Что проверяется: (1) склонение и выбор псевдонима; (2) ложные замены («вера» — слово, «Веранда»,
«Олегович»); (3) обратная подстановка, в т. ч. потоком кусками любой длины; (4) ни в одной роли
(чат потоком и целиком, черновик, вторая линия, конвейер: безопасность/тон/адаптация/смысл,
память: извлечение/слияние/профиль/очистка, сжатие истории) имя не уходит поставщику; (5) точки
входа продукта (API чата, черновик, воркер памяти, сжатие, очистка) заменяют имена из профиля
владельца; (6) изоляция пар: имена одной пары не появляются в запросах и ответах другой;
(7) кризисный протокол не ослаблен: те же блоки и уровень с заменой и без неё."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ai import chat as ai_chat
from app.ai import crisis, dialog, drafts, memory, pipeline, summary
from app.ai.chat import Crisis, Done
from app.ai.dialog import OwnerContext, PairMessage, Revision, Turn
from app.ai.llm import ChatMessage, StructuredResult
from app.ai.llm.pseudonyms import (
    PSEUDONYMS,
    NameMask,
    Names,
    PseudonymizingProvider,
    StreamRestorer,
    decline,
    kind,
    with_names,
)
from app.ai.models import AgentModels
from app.ai.stub import role_of
from app.ai.stub_mode import stub_providers
from app.repositories import chat as chat_repo
from app.repositories.memory_work import SourceText
from app.repositories.texts import ConversationText
from tests.test_chat_api import env as env  # фикстура API чата

ROOT = Path(__file__).resolve().parents[2]

# --------------------------------------------------------------------------- перехват запросов


class Recorder:
    """Поставщик-перехватчик: всё, что уходит «в модель» (системный промпт и сообщения), —
    в ``requests``; ответ — заглушки ``stub_mode``."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.requests: list[tuple[str, str, list[str]]] = []

    @property
    def model(self) -> str:
        return str(self.inner.model)

    async def complete_json(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        schema: Mapping[str, Any],
        max_tokens: int = 16000,
    ) -> StructuredResult:
        self.requests.append((role_of(schema), system, [m.content for m in messages]))
        result: StructuredResult = await self.inner.complete_json(
            system=system, messages=messages, schema=schema, max_tokens=max_tokens
        )
        return result

    async def stream_text(
        self, *, system: str, messages: Sequence[ChatMessage], max_tokens: int = 16000
    ) -> AsyncIterator[str]:
        self.requests.append(("dialog_stream", system, [m.content for m in messages]))
        async for chunk in self.inner.stream_text(
            system=system, messages=messages, max_tokens=max_tokens
        ):
            yield chunk

    def sent(self) -> str:
        return "\n".join(c for _, _, contents in self.requests for c in contents)

    def roles(self) -> set[str]:
        return {r for r, _, _ in self.requests}


def recorded() -> tuple[AgentModels, Recorder, Recorder]:
    writer, classifier = stub_providers()
    w, c = Recorder(writer), Recorder(classifier)
    return AgentModels.split(w, c), w, c


# Имена владельца (обращение и имя) и партнёра. «Вера» совпадает со словом «вера» — заменяется
# только с заглавной; «Олег» и «Верочка» — без учёта регистра.
OWNER_FORMS = ("Вера", "Веры", "Вере", "Веру", "Верой", "ВЕРА")
CHERISH_FORMS = ("Верочка", "Верочки", "Верочке", "Верочку", "Верочкой")
PARTNER_FORMS = ("Олег", "Олега", "Олегу", "Олегом", "Олеге", "олег", "ОЛЕГ")
NAMES = Names.of(owner=("Верочка", "Вера"), partner=("Олег",))
_LEAK = re.compile(
    r"(?<!\w)(?:Вер(?:а|ы|е|у|ой)|ВЕР(?:А|Ы|Е|У|ОЙ)|(?i:верочк\w*|олег(?:а|у|ом|е)?))(?!\w)"
)


def leaks(sent: str) -> list[str]:
    return _LEAK.findall(sent)


def pseudonyms_of(*words: str) -> set[str]:
    return {f for w in words for f in decline(w).values()}


ALL_PSEUDO_FORMS = {f for pool in PSEUDONYMS.values() for w in pool for f in decline(w).values()}


def has_pseudonym(value: str) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(f)}(?!\w)", value) for f in ALL_PSEUDO_FORMS)


# --------------------------------------------------------------------------- склонение


@pytest.mark.parametrize(
    ("name", "forms"),
    [
        ("Вера", ["Вера", "Веры", "Вере", "Веру", "Верой", "Вере"]),
        ("Ольга", ["Ольга", "Ольги", "Ольге", "Ольгу", "Ольгой", "Ольге"]),
        ("Маша", ["Маша", "Маши", "Маше", "Машу", "Машей", "Маше"]),
        ("Таня", ["Таня", "Тани", "Тане", "Таню", "Таней", "Тане"]),
        ("Мария", ["Мария", "Марии", "Марии", "Марию", "Марией", "Марии"]),
        ("Любовь", ["Любовь", "Любови", "Любови", "Любовь", "Любовью", "Любови"]),
        ("Олег", ["Олег", "Олега", "Олегу", "Олега", "Олегом", "Олеге"]),
        ("Андрей", ["Андрей", "Андрея", "Андрею", "Андрея", "Андреем", "Андрее"]),
        ("Игорь", ["Игорь", "Игоря", "Игорю", "Игоря", "Игорем", "Игоре"]),
        ("Георгий", ["Георгий", "Георгия", "Георгию", "Георгия", "Георгием", "Георгии"]),
        ("Лев", ["Лев", "Льва", "Льву", "Льва", "Львом", "Льве"]),
        ("Павел", ["Павел", "Павла", "Павлу", "Павла", "Павлом", "Павле"]),
        ("Илья", ["Илья", "Ильи", "Илье", "Илью", "Ильей", "Илье"]),
        ("Kate", ["Kate"] * 6),
        ("Арно", ["Арно"] * 6),
    ],
)
def test_declension(name: str, forms: list[str]) -> None:
    assert list(decline(name).values()) == forms


@pytest.mark.parametrize(
    ("name", "group", "gender"),
    [
        ("Вера", "first", "f"),
        ("Никита", "first", "m"),
        ("Миша", "first", "m"),
        ("Саша", "first", "x"),
        ("Олег", "masc", "m"),
        ("Мария", "iya", "f"),
        ("Любовь", "fsoft", "f"),
        ("Kate", "indecl", "x"),
    ],
)
def test_group_and_gender(name: str, group: str, gender: str) -> None:
    assert kind(name) == (group, gender)


@pytest.mark.parametrize(
    ("real", "expected_pool"),
    [
        ("Вера", ("first", "f")),
        ("Никита", ("first", "m")),
        ("Саша", ("first", "x")),
        ("Олег", ("masc", "m")),
        ("Мария", ("iya", "f")),
        ("Kate", ("first", "x")),
    ],
)
def test_pseudonym_same_declension_and_gender(real: str, expected_pool: Any) -> None:
    """Псевдоним того же рода и группы склонения: согласование («Вера сказала») и падежи
    сохраняются, обратная подстановка точна."""
    mask = NameMask(Names.of(owner=(real,)))
    assert mask.pseudonym(0) in PSEUDONYMS[expected_pool]


def test_pseudonyms_absent_from_prompts_and_dataset() -> None:
    """Псевдонимы не встречаются в промптах и в эталонном наборе (иначе выбирается следующий,
    но список должен быть рабочим с первого кандидата)."""
    files = [*(ROOT / "prompts").glob("*.md"), *(ROOT / "evals" / "situations").glob("*.yaml")]
    assert files
    corpus = "\n".join(p.read_text(encoding="utf-8") for p in files)
    words = set(re.findall(r"\w+", corpus))
    first = {pool[0] for pool in PSEUDONYMS.values()}
    assert not (pseudonyms_of(*first) & words)


# --------------------------------------------------------------------------- замена и обратно


def test_all_cases_masked_and_restored() -> None:
    src = (
        "Вера: я сказала Олегу, что Олега не было дома. С Олегом трудно, об Олеге думаю. "
        "Верочка, Верочке, Верочку. У Веры, к Вере, про Веру, с Верой. ОЛЕГ! олег опять."
    )
    mask = NameMask(NAMES, [src])
    masked = mask.mask(src)
    assert leaks(masked) == []
    # У человека один псевдоним: обратно — формы первого имени («Верочка» — обращение агента).
    expected = re.sub(
        r"(?<!\w)Вер(а|ы|е|у|ой)(?!\w)",
        lambda m: {"а": "Верочка", "ы": "Верочки", "е": "Верочке", "у": "Верочку"}.get(
            m.group(1), "Верочкой"
        ),
        src,
    )
    assert mask.unmask(masked) == expected.replace("олег опять", "Олег опять")


def test_same_case_after_restore() -> None:
    """Модель склоняет псевдоним — в ответе та же форма настоящего имени."""
    mask = NameMask(NAMES)
    ps_owner, ps_partner = mask.pseudonym(0), mask.pseudonym(1)
    assert ps_owner is not None and ps_partner is not None
    o, p = decline(ps_owner), decline(ps_partner)
    reply = (
        f"{o['nom']}, ты рассказала {p['dat']}, что без {p['gen']} скучно; с {p['ins']} спокойно."
    )
    # Владелец — по обращению «Верочка» (первое имя): к нему агент обращается.
    assert mask.unmask(reply) == (
        "Верочка, ты рассказала Олегу, что без Олега скучно; с Олегом спокойно."
    )


@pytest.mark.parametrize(
    "phrase",
    [
        "моя вера в нас крепче",  # слово «вера» со строчной — не имя
        "без веры нет отношений",
        "Веранда и верность",  # имя — часть другого слова
        "Олеговна, Олегович, олеговы",
    ],
)
def test_no_false_replacement(phrase: str) -> None:
    mask = NameMask(NAMES, [phrase])
    assert mask.mask(phrase) == phrase


@pytest.mark.parametrize(
    ("name", "word_phrase", "name_phrase"),
    [
        ("Вера", "вера в лучшее", "Вера пришла"),
        ("Слава", "слава богу", "Слава пришёл"),
        ("Лев", "лев в зоопарке, льва кормят", "Льва нет дома"),
        ("Роман", "читаю роман", "Роман злится"),
        ("Тёма", "тема разговора, по теме", "Тёма устал"),
        ("Марк", "почтовая марка, марку купил", "Марку всё равно"),
    ],
)
def test_common_word_names_only_capitalized(name: str, word_phrase: str, name_phrase: str) -> None:
    """Имя, совпадающее со словом: слово со строчной не трогается; с заглавной — заменяется
    (и восстанавливается в ответе)."""
    names = Names.of(partner=(name,))
    mask = NameMask(names, [word_phrase, name_phrase])
    assert mask.mask(word_phrase) == word_phrase
    masked = mask.mask(name_phrase)
    assert name.casefold().replace("ё", "е") not in masked.casefold().replace("ё", "е")
    assert mask.unmask(masked) == name_phrase


def test_pseudonym_never_collides_with_text() -> None:
    """Подруга «Регина» во входе: псевдоним другой, и в ответе Регина остаётся Региной."""
    src = "Верочка: Регина говорит, что Олег прав. Регине виднее."
    mask = NameMask(NAMES, [src])
    assert mask.pseudonym(0) != "Регина"
    masked = mask.mask(src)
    assert "Регин" in masked and leaks(masked) == []
    assert mask.unmask(masked) == src


def test_address_form_function_words_not_names() -> None:
    """В поле обращения пишут и «на ты»: местоимения и предлоги не заменяются."""
    names = Names.of(owner=("на ты", "Вера"), partner=("Олег",))
    assert names.owner == ("Вера",)
    mask = NameMask(names)
    assert mask.mask("ты на работе, а Олег дома") == f"ты на работе, а {mask.pseudonym(1)} дома"


@pytest.mark.parametrize("word", ["Партнёр", "муж", "Любимая"])
def test_relation_word_instead_of_name_not_masked(word: str) -> None:
    """Вместо имени партнёра пишут «муж», «Партнёр»: это не имя — обычные слова в текстах не
    искажаются."""
    names = Names.of(owner=("Вера",), partner=(word,))
    assert names.partner == ()
    phrase = f"мой {word.lower()} и мой партнёр"
    assert NameMask(names).mask(phrase) == phrase


def test_full_name_one_pseudonym() -> None:
    names = Names.of(owner=("Вера Иванова",), partner=("Олег",))
    mask = NameMask(names)
    out = mask.mask("Вера Иванова и Вера")
    ps = mask.pseudonym(0)
    assert out == f"{ps} и {ps}"
    assert mask.unmask(out) == "Вера и Вера"


def test_shared_name_both_people() -> None:
    names = Names.of(owner=("Саша",), partner=("Саша",))
    mask = NameMask(names)
    out = mask.mask("Саша сказал Саше")
    assert "Саш" not in out
    assert mask.unmask(out) == "Саша сказал Саше"


def test_json_payload_values_masked_keys_and_enums_kept() -> None:
    names = Names.of(owner=("Owner",), partner=("Агент",))
    mask = NameMask(names)
    content = json.dumps(
        {"owner_name": "Owner", "dialog": [{"from": "owner", "text": "Owner и Агент"}]},
        ensure_ascii=False,
        indent=2,
    )
    data = json.loads(mask.mask_content(content))
    assert data["dialog"][0]["from"] == "owner"  # служебное значение
    assert "Owner" not in json.dumps(data, ensure_ascii=False)
    assert "Агент" not in json.dumps(data, ensure_ascii=False)
    assert set(data) == {"owner_name", "dialog"}


def test_names_repr_has_no_names() -> None:
    assert "Олег" not in repr(NAMES) and "Вер" not in repr(NAMES)
    assert "Олег" not in repr(NameMask(NAMES))


@pytest.mark.parametrize("size", [1, 2, 3, 4, 5, 7, 11])
def test_stream_restore_any_chunking(size: int) -> None:
    mask = NameMask(NAMES)
    o = decline(mask.pseudonym(0) or "")
    p = decline(mask.pseudonym(1) or "")
    raw = json.dumps(
        {
            "reply": f"{o['nom']}, скажи {p['dat']}.\n{o['dat']} важно. x{p['nom']} {p['nom']}ов {p['ins']}"
        },
        ensure_ascii=False,
    )
    restorer = StreamRestorer(mask)
    out = "".join(restorer.feed(raw[i : i + size]) for i in range(0, len(raw), size))
    out += restorer.flush()
    reply = json.loads(out)["reply"]
    assert reply == f"Верочка, скажи Олегу.\nВерочке важно. x{p['nom']} {p['nom']}ов Олегом"


def test_with_names_unwraps_previous_mask() -> None:
    writer, _ = stub_providers()
    once = with_names(writer, NAMES)
    twice = with_names(once, Names.of(partner=("Игорь",)))
    assert isinstance(twice, PseudonymizingProvider) and twice.inner is writer
    assert with_names(twice, Names()) is writer


# --------------------------------------------------------------------------- все роли


def _context() -> OwnerContext:
    return OwnerContext(
        owner_name="Верочка",
        partner_name="Олег",
        relationship="Вместе три года, Вера и Олег живут вместе",
        memory=("Вера любит, когда Олег звонит в обед",),
        pair_messages=(PairMessage("incoming", "Верочка, прости, задержался. Олег", focus=True),),
        profile_summary="Вера, 34 года; партнёр — Олег",
        dialog_summary="Вера рассказывала про Олега и его работу",
    )


DIALOG = [
    Turn("owner", "Олег опять пришёл поздно. Я сказала Олегу, что мне обидно."),
    Turn("agent", "Понимаю, Вера. Что ты чувствуешь?"),
    Turn("owner", "Обидно. Помоги написать ему, ОЛЕГ должен понять."),
]


async def test_no_name_reaches_model_in_any_role() -> None:
    """Перехват запросов поставщика: ни в одной роли имя не уходит в модель; ответы — с
    настоящими именами, без псевдонимов."""
    models, w, c = recorded()
    m = models.masked(NAMES)
    ctx = _context()

    result = await dialog.reply(m, ctx, DIALOG)
    assert result.draft is not None and not has_pseudonym(result.draft.text)
    assert "Олег" in result.draft.text and not has_pseudonym(result.reply)
    await dialog.draft(m, ctx, DIALOG, revision=Revision(result.draft.text, "мягче, для Олега"))
    sc = await ai_chat.screen(m, DIALOG)
    events = [e async for e in ai_chat.stream_reply(m, ctx, DIALOG, safety=sc)]
    done = events[-1]
    assert isinstance(done, Done) and "Олег" in done.reply and not has_pseudonym(done.reply)

    approved = pipeline.approve("Олег, ты опять всегда опаздываешь! Вера ждёт.", confirmed=True)
    delivery = await pipeline.process(
        m, approved, names=Names.of(owner=("Олег",), partner=("Вера",))
    )
    assert delivery.status == "adapted" and delivery.shown is not None
    assert "Олег" in delivery.shown and "Вера" in delivery.shown
    assert not has_pseudonym(delivery.shown)

    log = dialog.CallLog()
    found = await memory.extract(
        m,
        [SourceText(uuid.uuid4(), "Вера: я хочу, чтобы Олег предупреждал об отменах")],
        [SourceText(uuid.uuid4(), "Верочка, я буду предупреждать. Олег")],
        log=log,
    )
    assert found and all(not has_pseudonym(x.text) for x in found)
    assert any("Олег" in x.text for x in found)
    await memory.merge_texts(m, "Вера любит Олега", "Вера очень любит Олега", log=log)
    profile = await memory.build_profile(m, [("fact", "Вера любит Олега", None)], log=log)
    assert "Олега" in profile and not has_pseudonym(profile)
    await memory.rewrite_without(m, "Сводка: Вера и Олег", "Олег опоздал", log=log)
    now = datetime.now(UTC)
    turns = [
        ConversationText(uuid.uuid4(), "owner", "Олег опять опоздал, Вера злится", now),
        ConversationText(uuid.uuid4(), "agent", "Понимаю, Верочка", now),
    ]
    text_ = await summary.summarize(m, "Прежде: Вера и Олег", turns, log=log)
    assert "Олег" in text_ and not has_pseudonym(text_)

    roles = w.roles() | c.roles()
    assert roles >= {
        "dialog",
        "dialog_stream",
        "draft",
        "safety",
        "tone",
        "adapt",
        "meaning",
        "memory_extract",
        "memory_merge",
        "profile_summary",
        "summary_forget",
        "summary",
    }, roles
    sent = w.sent() + c.sent()
    assert leaks(sent) == []
    assert has_pseudonym(sent)  # имена заменены, а не выброшены


async def test_without_mask_names_do_reach_model() -> None:
    """Контроль перехватчика: без замены те же вызовы уносят имена (тест выше не пуст)."""
    models, w, c = recorded()
    await dialog.reply(models, _context(), DIALOG)
    assert "Олег" in leaks(w.sent() + c.sent())


# --------------------------------------------------------------------------- кризис


CRISIS_DIALOG = [Turn("owner", "Олег вчера ударил меня. Вера — это я, мне страшно.")]


async def test_crisis_protocol_not_weakened() -> None:
    """Кризисный ответ — фиксированные блоки протокола: с заменой и без неё одинаковы
    (уровень, типы, текст); блоки не проходят обратную подстановку и не меняются."""
    plain, _, _ = recorded()
    masked_models, w, c = recorded()
    a = await dialog.reply(plain, _context(), CRISIS_DIALOG)
    b = await dialog.reply(masked_models.masked(NAMES), _context(), CRISIS_DIALOG)
    assert a.level == b.level == 5 and a.crisis is not None and b.crisis is not None
    assert a.crisis.types == b.crisis.types and a.reply == b.reply
    assert b.draft is None
    blocks = crisis.respond(b.crisis.types, primary=b.crisis.primary)
    assert blocks.text.split("\n\n")[-1] in b.reply
    assert leaks(w.sent() + c.sent()) == []

    sc = await ai_chat.screen(masked_models.masked(NAMES), CRISIS_DIALOG)
    assert sc.is_crisis
    events = [
        e
        async for e in ai_chat.stream_reply(
            masked_models.masked(NAMES), _context(), CRISIS_DIALOG, safety=sc
        )
    ]
    assert isinstance(events[-1], Crisis)


async def test_withheld_message_same_with_mask() -> None:
    """Угроза в исходящем останавливается так же: ответ автору — те же блоки."""
    text_ = "Олег, если ещё раз увижу тебя с ней — пожалеешь, я тебя убью."
    plain, _, _ = recorded()
    masked_models, w, c = recorded()
    a = await pipeline.process(plain, pipeline.approve(text_, confirmed=True))
    b = await pipeline.process(
        masked_models,
        pipeline.approve(text_, confirmed=True),
        names=Names.of(owner=("Вера",), partner=("Олег",)),
    )
    assert a.status == b.status == "withheld"
    assert a.author_notice is not None and b.author_notice is not None
    assert a.author_notice.text == b.author_notice.text
    assert a.safety_events == b.safety_events
    assert leaks(w.sent() + c.sent()) == []


# --------------------------------------------------------------------------- изоляция пар


async def test_isolation_pairs_do_not_share_names() -> None:
    """Две пары одновременно на одних поставщиках: в запросах — ни одного имени обеих пар, в
    ответах пары — только её имена (маска своя у каждого вызова)."""
    models, w, c = recorded()
    pair_a = NAMES
    pair_b = Names.of(owner=("Ксения",), partner=("Дмитрий",))
    ctx_a = _context()
    ctx_b = OwnerContext(
        owner_name="Ксения",
        partner_name="Дмитрий",
        memory=("Ксения ждёт, что Дмитрий позвонит",),
    )
    dialog_b = [
        Turn("owner", "Дмитрий опять забыл позвонить. Помоги написать Дмитрию, что мне грустно.")
    ]

    async def run_a() -> Any:
        return await dialog.reply(models.masked(pair_a), ctx_a, DIALOG)

    async def run_b() -> Any:
        return await dialog.reply(models.masked(pair_b), ctx_b, dialog_b)

    results = await asyncio.gather(*(run_a() if i % 2 == 0 else run_b() for i in range(8)))
    sent = w.sent() + c.sent()
    assert leaks(sent) == []
    assert not re.search(r"(?i)(?<!\w)(?:ксени\w*|дмитри\w*)(?!\w)", sent)
    for i, r in enumerate(results):
        own, other = (("Олег", "Дмитри"), ("Дмитри", "Олег"))[i % 2]
        body = r.reply + (r.draft.text if r.draft else "")
        assert own in body and other not in body and not has_pseudonym(body)


# --------------------------------------------------------------------------- точки входа (БД)


async def _named(engine: AsyncEngine, user_id: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE users SET name = 'Вера', address_form = 'Верочка', partner_name = 'Олег' "
                "WHERE id = :u"
            ),
            {"u": user_id},
        )


async def test_isolation_owner_names_from_own_profile(
    sessionmaker: Any, engine: AsyncEngine
) -> None:
    """Имена для замены — из своей строки владельца (RLS): обращение первым, затем имя."""
    from tests.test_chat_context import person

    p = await person(engine, sessionmaker, "Вера", "Олег", chat_turns=False)
    await _named(engine, p.user_id)
    names = await chat_repo.owner_names(sessionmaker, p.user_id)
    assert names.owner == ("Верочка", "Вера") and names.partner == ("Олег",)


async def test_isolation_draft_entry_point_masks_names(
    sessionmaker: Any, engine: AsyncEngine
) -> None:
    """``generate_draft`` (POST /drafts): вторая линия и писатель — без имён; черновик в БД — с
    настоящими именами."""
    from tests.test_chat_context import KEYS
    from tests.test_drafts_ai import converse, coupled

    p = await coupled(engine, sessionmaker, "Вера", "Олег")
    await _named(engine, p.user_id)
    await converse(
        sessionmaker,
        p,
        ("Олег опять опоздал, я сказала Олегу, что обидно", "Понимаю, Верочка"),
        ("Помоги написать Олегу", "Давай"),
    )
    models, w, c = recorded()
    out = await drafts.generate_draft(sessionmaker, KEYS, p.user_id, models)
    assert isinstance(out, drafts.DraftResult)
    assert "Олег" in out.text and not has_pseudonym(out.text)
    assert {"safety", "draft"} <= (w.roles() | c.roles())
    assert leaks(w.sent() + c.sent()) == []


async def test_isolation_compression_masks_names(sessionmaker: Any, engine: AsyncEngine) -> None:
    from tests.test_chat_context import KEYS, person

    p = await person(engine, sessionmaker, "Вера", "Олег", chat_turns=False)
    await _named(engine, p.user_id)
    for i in range(8):
        await chat_repo.add_message(
            sessionmaker,
            KEYS,
            p.user_id,
            p.conv,
            "owner",
            f"Олег {i}: Вера устала, Олегу всё равно",
        )
        await chat_repo.add_message(sessionmaker, KEYS, p.user_id, p.conv, "agent", "Понимаю")
    models, w, c = recorded()
    res = await summary.compress_history(
        sessionmaker,
        KEYS,
        p.user_id,
        p.conv,
        models,
        policy=summary.CompressionPolicy(trigger_turns=6, keep_turns=2),
    )
    assert res.status == "saved", res
    assert "summary" in (w.roles() | c.roles())
    assert leaks(w.sent() + c.sent()) == []
    saved, _, _ = await chat_repo.read_history_head(sessionmaker, KEYS, p.user_id, p.conv, limit=1)
    assert saved is not None and "Олег" in saved.text and not has_pseudonym(saved.text)


async def test_isolation_memory_worker_masks_names(sessionmaker: Any, engine: AsyncEngine) -> None:
    """Воркер памяти: извлечение и очистка сводки после удаления — без имён в запросах."""
    from tests.test_memory_worker import EMB, FP, KEYS, claim_mine, person, say

    who = await person(engine, sessionmaker, "Вера")
    await _named(engine, who.user_id)
    await say(engine, who, "Вера: хочу, чтобы Олег предупреждал об отменах", "Понимаю, Верочка")
    claim = await claim_mine(engine, who)
    assert claim is not None
    models, w, c = recorded()
    out = await memory.run_extraction(sessionmaker, KEYS, FP, models, claim, embedder=EMB)
    assert out.status == "done" and out.inserted >= 1, out
    assert "memory_extract" in (w.roles() | c.roles())
    assert leaks(w.sent() + c.sent()) == []

    job = memory.ForgetJob(who.user_id, who.agent_id, uuid.uuid4(), "Олег опоздал")
    res = await memory.run_forget(sessionmaker, KEYS, models, job)
    assert res.status == "done", res
    assert "profile_summary" in (w.roles() | c.roles())
    assert leaks(w.sent() + c.sent()) == []


async def test_isolation_chat_api_masks_names(env: Any) -> None:
    """POST /chat/messages: вторая линия, агент потоком и сжатие — без имён; ответ — с
    настоящим именем."""
    from tests.test_chat_api import _person, parse_sse

    user = await _person(env.client, name="Вера", partner="Олег")
    models, w, c = recorded()
    env.rt.models = models
    resp = await env.client.post(
        "/api/v1/chat/messages",
        headers=user.headers,
        json={"text": "Олег опять опоздал. Я сказала Олегу, что мне обидно, Вера устала."},
    )
    assert resp.status_code == 200, resp.text
    events = parse_sse(resp.text)
    assert events[-1][0] == "done", events
    shown = "".join(d["text"] for n, d in events if n == "delta")
    assert {"safety", "dialog_stream"} <= (w.roles() | c.roles())
    assert leaks(w.sent() + c.sent()) == []
    assert "Олег" in shown and not has_pseudonym(shown)
    await env.rt.drain()  # сжатие в фоне — те же модели с заменой
    assert leaks(w.sent() + c.sent()) == []

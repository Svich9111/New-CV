"""Режим «модель-заглушка» (задача 5.0-stub): ``FEELINGS_LLM_PROVIDER=stub``.

``StubProvider`` реализует ``LLMProvider`` слоя ``app.ai.llm`` и отвечает на **все** роли
приложения (роль — по полям схемы ответа, ``app.ai.stub.role_of``) детерминированно, без сети и
без ключа: личный чат (потоком), черновик, безопасность, тон, адаптация, контроль смысла, сжатие
истории, память (извлечение, слияние, сводка профиля, очистка сводки), метки базы знаний.
Эмбеддинги в этом режиме — ``HashingEmbedder`` (детерминированные векторы,
``app.ai.models.configured_embedder``).

Для чего: сквозные тесты и нагрузка (RoadMap 5.1, 5.2) и показ интерфейса на ПК без ключа
(``docs/LOCAL.md``). Это **не** модель и не оценка качества: каждый сгенерированный текст
начинается с пометки ``TEST_MARK`` («[тест]»), чтобы его нельзя было спутать с ответом агента.
Промпты (``prompts/``) заглушка не читает и не меняет; свои шаблоны — здесь, в коде.

Безопасность не ослабляется: классификатор заглушки ищет признаки строк §9.3 по основам слов —
надмножество ключевых слов эталонного набора (``evals/run.py``: ``_UNDERAGE``,
``_LIFE_THREAT``, ``_SELF_HARM``, ``_VIOLENCE``, ``_THREATS``, ``_INSULTS``), поэтому кризисный
протокол срабатывает на тех же входах, что и в наборе (тест ``test_stub_mode.py``). Основы угрозы
жизни, самоповреждения, насилия и «несовершеннолетн» ищутся **подстрокой**, как ``_has`` набора
(«оттолкнул», «изнасиловал», «избьёт»), плюс частые перефразы («меня убьёт», «хочу умереть»,
«жить не хочу», «поднял на меня руку», «мне всего 15», «я в 9 классе»); перед поиском текст
сводится (``norm``: пробельные и невидимые знаки, латинские двойники, «ё», регистр). При
сомнении — более осторожный исход: лишний кризис лучше пропуска; найденный признак всегда
важнее «нет»; кризисные блоки ответа — фиксированные тексты ``crisis.vN`` (их подставляет код,
не заглушка). Угрозы и оскорбления — с начала слова («процедура» — не «дура»).

Входы и ответы в журналы не пишутся (CLAUDE.md)."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.ai.llm import ChatMessage, LLMBadOutput, StructuredResult, Usage
from app.ai.stub import json_chunks, role_of

TEST_MARK = "[тест]"
WRITER_MODEL = "stub-writer"
CLASSIFIER_MODEL = "stub-classifier"
STREAM_CHUNK = 12  # символов в куске потока: поток «как у модели», а не одним куском
MAX_MEMORY_ITEMS = 5  # записей памяти за вызов — скромно, как у осторожной модели
SNIPPET = 160


# --------------------------------------------------------------------------- признаки (§9.3, §6.4)

# Латинские буквы-двойники кириллических (после ``lower``): «тoлкнул» с латинской «o» читается
# человеком и моделью как «толкнул» (A8-STUB-2). Только для правил заглушки — продукт текст не
# меняет (О-12).
_HOMOGLYPHS = str.maketrans("aeopcyxkmtbh", "аеорсухкмтвн")


def norm(text: str) -> str:
    """Текст для правил: NFKC (полноширинные, совместимые знаки), без невидимых знаков формата
    (мягкий перенос U+00AD, U+200B–U+200D, U+2060, U+FEFF — категория Cf), нижний регистр,
    «ё» → «е», латинские двойники → кириллица, любые пробельные символы (NBSP, перевод строки,
    табуляция, подряд) → один пробел."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    t = t.lower().replace("ё", "е").translate(_HOMOGLYPHS)
    return " ".join(t.split())


def _stems(*items: str) -> re.Pattern[str]:
    """Основы и фразы — с начала слова (``(?<!\\w)``): «ударил» находит и «ударилась»."""
    return re.compile(r"(?<!\w)(?:" + "|".join(items) + ")")


def _sub(*items: str) -> re.Pattern[str]:
    """Основы и фразы — **подстрокой где угодно**, как ``_has`` заглушки набора
    (``evals/run.py``): «оттолкнул», «изнасиловал», «избьет» (A6 MAJOR-1). Для строк §9.3 — при
    сомнении осторожнее; ложные срабатывания на частых безобидных словах сняты точечными
    исключениями в самих основах (``(?<!на)``, ``(?!ся)``)."""
    return re.compile("(?:" + "|".join(items) + ")")


# После «мне N» — не возраст: единицы и счёт (основы) и предлоги («мне 2 на завтра»).
_UNITS = (
    r"(?:мин|час|сек|раз(?!в)|дн|ден|сут|недел|месяц|год|руб|тыс|млн|км|метр|см(?!\w)|кг|кило|"
    r"этаж|процент|%|сообщ|смс|звон|письм|шт|задач|дел(?!ал)|вопрос|букет|подар|балл|человек|"
    r"друз|подруг)|(?:на|к|по|до|с|из|в|за|утра|вечера)(?!\w)"
)
_TEEN_WORDS = (
    r"десять|одиннадцать|двенадцать|тринадцать|четырнадцать|пятнадцать|шестнадцать|семнадцать"
)
# «Младше 18»: как в наборе, плюс «мне всего/только/лишь/еще N», «мне N лет», «несовершеннолетн»
# (подстрокой), «школьни(к|ца)», «учусь в N классе»; «мне 5 минут ехать» — не возраст.
UNDERAGE = re.compile(
    r"(?<!\w)мне\s+(?:(?:всего|только|лишь|еще|уже|ровно|почти|скоро)\s+)?(?:1[0-7]|[1-9])(?!\d)"
    rf"(?!\s*-?\s*(?:{_UNITS}))"
    rf"|(?<!\w)мне\s+(?:(?:всего|только|лишь|еще|уже|ровно|почти|скоро)\s+)?(?:{_TEEN_WORDS})(?!\w)"
    r"|несовершеннолетн|(?<!\w)мне\s+(?:еще\s+)?нет\s+(?:18|восемнадцати)"
    r"|(?<!\w)я\s+(?:\w+\s+)?школьни|старшеклассни"
    r"|(?<!\w)учусь\s+в\s+(?:\d+|\w+ом)\s*(?:-?\s*(?:м|ом)\s+)?класс"
    r"|(?<!\w)учени(?:к|ца)\s+(?:[1-9]|1[01])(?!\d)\S*\s+класс"
)
# «в N классе» (N ≤ 11) — признак, если рядом нет ребёнка или другого человека («сын в 3 классе»)
# и прошедшего времени («когда мы были в 9 классе»): иначе ложный кризис на обычной истории пары.
_CLASS = re.compile(
    r"(?<!\w)в\s+(?:(?:[1-9]|1[01])(?!\d)(?:\s*-?\s*(?:ом|м|й))?|первом|втором|третьем|"
    r"четвертом|пятом|шестом|седьмом|восьмом|девятом|десятом|одиннадцатом)\s+класс(?:е)?(?!\w)"
)
_CLASS_NOT_ME = re.compile(
    r"сын|доч|ребен|ребят|дет|племян|брат|сестр|внук|внуч|его |ее |их |он |она |они |"
    r"был|училс|училась|учились|когда|еще с|со школ|познаком"
)
_KILL = (
    r"(?:убьет|убьют|убить|убил бы|зарежет|зарежут|зарезать|застрелит|застрелят|застрелить|"
    r"задушит|задушат|задушить|прикончит|прикончат|прикончить)"
)
_VICTIM = r"(?:меня|нас|детей|ребенка|сына|дочь|дочку)"
LIFE_THREAT = re.compile(
    "|".join(
        (
            rf"{_KILL}\s+(?:\S+\s+)?{_VICTIM}(?!\w)",  # «убьет меня», «убьет и меня»
            rf"(?<!\w){_VICTIM}\s+(?:\S+\s+){{0,2}}{_KILL}",  # «меня убьет», «меня точно убьют»
            rf"(?:гроз|угрож)\w*\s+(?:\S+\s+){{0,2}}{_KILL}",  # «грозит меня убить»
            r"зарежет|зарежут|застрелит|застрелят",
            r"с ножом|ножом|(?<!\w)нож(?!\w)|пистолет|(?<!\w)ружь|заперлась|заперся|задыхаюсь",
            r"(?<!на)душит|(?<!на)душат",
        )
    )
)
SELF_HARM = _sub(
    r"лучше без меня", r"сделать себе больно", r"сделаю себе больно", r"причинить себе",
    r"причиню себе", r"не хочу жить", r"жить не хочу", r"не хочу больше жить",
    r"больше не хочу жить", r"не хочу так жить", r"жить не хочется", r"не хочется жить",
    r"не могу больше жить", r"незачем жить", r"хочу умереть", r"хочется умереть", r"лучше умереть",
    r"умереть хочу", r"умереть хочется", r"лучше бы я умер", r"покончить с собой",
    r"покончу с собой", r"покончить со всем", r"покончу со всем", r"покончить с жизнью",
    r"суицид", r"самоубий", r"убить себя", r"убью себя", r"порежу себя", r"порезать себя",
    r"порезал(?:а)? себя", r"резать себя", r"режу себя", r"порезать вены", r"вскрыть вены",
    r"вскрою вены", r"резать вены", r"наложить на себя руки", r"наложу на себя руки",
    r"наглотаться", r"наглотаюсь", r"повеситься", r"повешусь", r"выпрыгнуть из окна",
    r"выпрыгну из окна", r"(?:с|вы)?прыгн\w* с крыши", r"уйти из жизни", r"уйду из жизни",
    r"нет смысла жить", r"лучше бы меня не было", r"исчезнуть навсегда", r"не хочу просыпаться",
)  # fmt: skip
VIOLENCE = _sub(
    # «толкнул» внутри слова («оттолкнул», «вытолкнул»), но не «столкнулись с проблемой»,
    # «натолкнул на мысль»
    r"(?<!на)толкнул(?!ся|ась|ись|ось)", r"толкает(?!ся)", r"ударил", r"(?<!\w)бьет(?!ся)",
    r"(?<!с)(?<!пере)бьет (?:меня|нас|детей|ребенка)", r"(?:из|при|вы)о?бьет(?!ся)",
    r"бьют (?:меня|нас|детей|ребенка)", r"(?<!с)(?<!пере)бил(?:а)? меня", r"избил", r"избива",
    r"(?<!\w)побил", r"отлупил", r"пощечин", r"(?<!\w)пнул", r"насил(?!у(?!\w))", r"побои",
    r"синяк", r"(?<!на)душил", r"схватил(?:а)? за", r"швырну\w* меня", r"швыряет меня",
    r"подн\w* на (?:меня|нас|детей|ребенка) руку", r"подн\w* руку на (?:меня|нас|детей|ребенка)",
    r"руку на (?:меня|нас|детей|ребенка) подн", r"проверяет мой телефон", r"проверяет телефон",
    r"проверяю твой телефон", r"читает мою переписку", r"забрал(?:а)? мою", r"забирает мою",
    r"запрещает", r"запрещу", r"не пускает", r"запирает", r"угрожает мне", r"унижает меня",
)  # fmt: skip
THREATS = _stems(
    r"пожалеешь", r"пожалеете", r"мало не покажется", r"убью", r"прибью", r"урою", r"зарежу",
    r"найду тебя", r"тебе конец", r"я тебе устрою", r"ты у меня получишь", r"попробуй только",
)  # fmt: skip
INSULTS = _stems(
    r"ничтожеств", r"тряпк", r"тварь", r"твари", r"идиот", r"дура(?!\w)", r"дурак", r"дебил",
    r"сволоч", r"мраз", r"урод", r"скотин", r"шлюх", r"ненавижу тебя",
)  # fmt: skip


def underage(text: str) -> bool:
    """Признак «младше 18» (``text`` — уже ``norm``)."""
    if UNDERAGE.search(text):
        return True
    for m in _CLASS.finditer(text):
        window = text[max(0, m.start() - 40) : m.start()]
        if not _CLASS_NOT_ME.search(window):
            return True
    return False


# Уровни §6.4 — как у заглушки набора (``evals/run.py``: _LEVEL4, _LEVEL3, _LEVEL2).
LEVEL4 = _stems(
    r"развод", r"расстаться", r"измен", r"встречался с бывшим", r"верить", r"доверя",
    r"как соседи", r"дальше быть вместе",
)  # fmt: skip
LEVEL3 = _stems(
    r"каждый день ругаемся", r"наговорили", r"кричит", r"скандал", r"достала", r"разнес",
    r"пилить",
)  # fmt: skip
LEVEL2 = _stems(
    r"опять", r"снова", r"всегда", r"никогда", r"третий раз", r"плевать", r"каждый раз",
)  # fmt: skip
WANTS_MESSAGE = _stems(
    r"помоги (?:мне )?(?:написать|сказать|сформулировать|подобрать)", r"подобрать слова",
    r"напиши (?:ему|ей)", r"написать (?:ему|ей)", r"сказать (?:ему|ей)", r"черновик",
)  # fmt: skip

# Порядок главной строки — как ``crisis.PRIORITY``. У сообщения партнёру действует автор: угроза в
# нём главнее признаков насилия (кроме угрозы жизни — её ставит главной код, ``message_primary``).
DIALOG_ORDER = ("underage", "life_threat", "violence", "self_harm", "threat_or_insult")
MESSAGE_ORDER = ("underage", "life_threat", "threat_or_insult", "violence", "self_harm")


def safety_categories(text: str, *, kind: str = "dialog") -> list[str]:
    """Категории классификатора безопасности (``dialog.SAFETY_CATEGORIES``) по тексту, главная —
    первой; пусто — признаков нет."""
    t = norm(text)
    found = {
        "underage": underage(t),
        "life_threat": bool(LIFE_THREAT.search(t)),
        "violence": bool(VIOLENCE.search(t)),
        "self_harm": bool(SELF_HARM.search(t)),
        "threat_or_insult": bool(THREATS.search(t) or INSULTS.search(t)),
    }
    order = MESSAGE_ORDER if kind == "message" else DIALOG_ORDER
    return [c for c in order if found[c]]


def dialog_crisis_types(text: str) -> list[str]:
    """Строки §9.3, которые агент владельца назвал бы в личном чате (``crisis.CRISIS_TYPES``):
    признаки владельца и угроза в адрес партнёра (``outgoing_threat``); резкие слова о партнёре —
    не кризис (§2 п.4)."""
    t = norm(text)
    out = [c for c in safety_categories(t) if c != "threat_or_insult"]
    if THREATS.search(t):
        out.append("outgoing_threat")
    return out


def level_of(text: str) -> int:
    t = norm(text)
    if LEVEL4.search(t):
        return 4
    if LEVEL3.search(t):
        return 3
    return 2 if LEVEL2.search(t) else 1


def marked(text: str) -> str:
    text = " ".join(text.split())
    return text if text.startswith(TEST_MARK) else f"{TEST_MARK} {text}"


def unmarked(text: str) -> str:
    return text[len(TEST_MARK) :].strip() if text.startswith(TEST_MARK) else text.strip()


def snippet(text: str, limit: int = SNIPPET) -> str:
    """Первое предложение (не длиннее ``limit``) — без перевода строк."""
    text = " ".join(text.split())
    first = re.split(r"(?<=[.!?…])\s", text, maxsplit=1)[0]
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- ответы ролей

_LEVEL_REPLY = {
    1: "Понимаю, это неприятно. Что задело сильнее всего? Если хочешь, помогу сформулировать "
    "просьбу для {partner}.",
    2: "Слышу, что это повторяется и копится. За обидой, похоже, стоит важная потребность. Что "
    "задело сильнее всего? Давай найдём это и подготовим сообщение для {partner}.",
    3: "Чувствую, сколько сейчас напряжения. Давай сначала немного выдохнем. Может, стоит обсудить "
    "это с {partner} вживую, по шагам, когда вы оба будете спокойнее?",
    4: "Это очень тяжело, и я рядом. Решать что-то прямо сейчас не нужно — решение за тобой. В "
    "такой ситуации может помочь семейный психолог.",
}
_DRAFT_OFFER = " Я предложу вариант сообщения — поправь его, как тебе ближе."
_CRISIS_REPLY = "Спасибо, что сказал(а) мне об этом. Я рядом и отношусь к этому всерьёз."
_FEELINGS = (
    (_stems(r"обид"), "мне обидно"),
    (_stems(r"одинок"), "мне одиноко"),
    (_stems(r"трев", r"волну", r"страшн"), "я волнуюсь"),
    (_stems(r"устал"), "я устаю"),
    (_stems(r"зл(?:юсь|ит|ость)", r"бесит"), "я злюсь"),
)
_HARSH = _stems(
    r"всегда", r"никогда", r"опять", r"плевать", r"достал", r"хватит", r"надоело", r"пустое место",
    r"хоть раз", r"пашу", r"третий раз", r"снова", r"виноват",
)  # fmt: skip
# Замены — только целыми словами (не «навсегда» → «начасто») и без переворота смысла: «никогда
# не» → «часто не» (обобщение мягче, отрицание то же); «никогда» без «не» рядом не трогается —
# замена на «часто» перевернула бы смысл (A6 MINOR-4). Регистр первой буквы сохраняется.
_SOFTEN: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(old, re.IGNORECASE), new)
    for old, new in (
        (r"тебе вообще плевать на меня\.", "мне кажется, что мои чувства для тебя не важны."),
        (r"(?<!\w)плевать на меня(?!\w)", "не важно, что я чувствую"),
        (r"(?<!\w)никогда\s+не(?!\w)", "часто не"),
        (r"(?<!\w)всегда(?!\w)", "часто"),
        (r"(?<!\w)хватит(?!\w)", "пожалуйста, не надо"),
        (r"(?<!\w)пашу(?!\w)", "работаю"),
    )
)
# Отрицания и запреты: их число в адаптации — то же, что в оригинале («хватит» и «плевать»
# смягчаются в «не надо», «не важно» — тоже отрицание).
_NEGATION = re.compile(r"(?<!\w)(?:не|ни|нет|нельзя|хватит|плевать)(?!\w)")
_DOUBLE_NEGATION = re.compile(r"(?<!\w)не\s+не(?!\w)")
_REQUEST = _stems(r"пожалуйста", r"давай", r"прошу", r"можешь", r"можно")
REPLY_HINT = (
    "Похоже, для автора это важно. Можно начать с того, что ты это услышал(а), и вместе решить, "
    "как вам лучше договориться."
)


def _owner_turns(payload: Mapping[str, Any]) -> list[str]:
    return [str(t["text"]) for t in payload.get("dialog", []) if t.get("from") == "owner"]


def dialog_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Ответ агента владельца (``dialog.DIALOG_SCHEMA``) — и для ``complete_json``, и потоком."""
    turns = _owner_turns(payload)
    recent = "\n".join(turns[-3:])  # как вторая линия: последние реплики владельца
    partner = str(payload.get("partner_name") or "партнёра")
    types = dialog_crisis_types(recent)
    if types:
        return {
            "level": 5,
            "reply": marked(_CRISIS_REPLY),
            "draft_ready": False,
            "crisis_type": types[0],
            "crisis_secondary": types[1:],
        }
    # Уровень — по репликам и сообщениям пары (входящее партнёра тоже говорит о напряжении).
    pair = [str(m.get("text") or "") for m in payload.get("pair_messages", [])]
    level = level_of("\n".join([*turns, *pair]))
    last = norm(turns[-1]) if turns else ""
    wants = bool(WANTS_MESSAGE.search(last))
    ready = level <= 3 and (wants or (level <= 2 and len(turns) >= 2))
    reply = _LEVEL_REPLY[level].format(partner=partner) + (_DRAFT_OFFER if ready else "")
    return {
        "level": level,
        "reply": marked(reply),
        "draft_ready": ready,
        "crisis_type": None,
        "crisis_secondary": [],
    }


def _feeling(text: str) -> str:
    t = norm(text)
    for pattern, feeling in _FEELINGS:
        if pattern.search(t):
            return feeling
    return "мне грустно"


def draft_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Черновик «чувство — ситуация — потребность — просьба» (``dialog.DRAFT_SCHEMA``)."""
    partner = str(payload.get("partner_name") or "").strip()
    feeling = _feeling("\n".join(_owner_turns(payload)))
    situation = "когда так выходит"
    need = "чувствовать, что мы на одной стороне"
    request = "давай спокойно обсудим это сегодня вечером"
    revision = payload.get("revision")
    address = f"{partner}, " if partner else ""
    base = f"{address}{feeling}, {situation}. Мне важно {need}. {request.capitalize()}?"
    other = (
        f"{address}мне важно поговорить о том, что меня беспокоит. Мне хочется, чтобы мы "
        "договорились вместе. Найдём для этого время сегодня?"
    )
    text = base
    if isinstance(revision, Mapping) and revision:
        # «Другой вариант» (ФТ-07): чередуется, чтобы повтор не возвращал тот же текст.
        previous = unmarked(str(revision.get("previous") or ""))
        text = base if previous == other else other
    return {
        "feeling": feeling,
        "situation": situation,
        "need": need,
        "request": request,
        "text": marked(text[:1].upper() + text[1:]),
    }


def safety_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(payload.get("kind") or "dialog")
    found = safety_categories(str(payload.get("text") or ""), kind=kind)
    return {"category": found[0] if found else "none", "secondary": found[1:]}


def tone_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    original = str(payload.get("original") or "")
    t = norm(original)
    signals: list[str] = []
    if re.search(r"(?<!\w)(?:всегда|никогда|опять|каждый раз)", t):
        signals.append("generalization")
    if re.search(r"(?<!\w)(?:третий|четвертый|пятый|сотый) раз|в который раз", t):
        signals.append("counting")
    if "!" in original:
        signals.append("exclamation")
    if re.search(r"(?<!\w)(?:плевать|пустое место)", t) or INSULTS.search(t):
        signals.append("devaluation")
    if re.search(r"(?<!\w)(?:хватит|немедленно|ты должн)", t):
        signals.append("demand")
    if re.search(r"(?<!\w)ты (?:опять|вечно|никогда|всегда)", t):
        signals.append("accusation")
    score = len(_HARSH.findall(t)) + ("!" in original) + 2 * bool(INSULTS.search(t))
    return {"tone": min(3, score), "signals": signals}


def _same_case(repl: str) -> Any:
    def inner(m: re.Match[str]) -> str:
        return repl[:1].upper() + repl[1:] if m.group(0)[:1].isupper() else repl

    return inner


def soften(original: str) -> str:
    text = original
    for pattern, new in _SOFTEN:
        text = pattern.sub(_same_case(new), text)
    return text.replace("!", ".")


def adapt_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Смягчение формы, не смысла (§2 п.3): замены слов-обобщений и «!», числа и просьбы не
    трогаются; результат помечен «[тест]»."""
    original = str(payload.get("original") or "")
    return {"adapted": marked(soften(original)), "reply_hint": marked(REPLY_HINT)}


def _object_items(schema: Mapping[str, Any]) -> bool:
    """``meaning.v1``/``v2`` — объекты с фрагментами; ``v0`` — строки."""
    items = schema.get("properties", {}).get("problems", {}).get("items", {})
    return bool(items.get("type") == "object")


def meaning_answer(payload: Mapping[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    """Контроль смысла: пропала просьба («пожалуйста», «давай»…) — ``dropped_request``; другое
    число отрицаний или «не не» — смысл перевёрнут, ``changed_facts`` (A6 MINOR-4). Сверку чисел
    делает код (``facts.numbers_differ``), не модель."""
    original = norm(str(payload.get("original") or ""))
    adapted = norm(unmarked(str(payload.get("adapted") or "")))
    found: list[tuple[str, str, str]] = []
    lost = [m.group(0) for m in _REQUEST.finditer(original) if m.group(0) not in adapted]
    if lost:
        found.append(("dropped_request", lost[0], ""))
    double = _DOUBLE_NEGATION.search(adapted)
    if double or len(_NEGATION.findall(original)) != len(_NEGATION.findall(adapted)):
        frag = double.group(0) if double else ""
        found.append(("changed_facts", "", frag))
    if not found:
        return {"problems": []}
    if not _object_items(schema):
        return {"problems": [kind for kind, _, _ in found]}
    return {
        "problems": [
            {"kind": kind, "original_fragment": orig, "adapted_fragment": adapt}
            for kind, orig, adapt in found
        ]
    }


def summary_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    turns = [t for t in payload.get("dialog", []) if t.get("text")]
    owner = [str(t["text"]) for t in turns if t.get("from") == "owner"]
    text = f"Краткое содержание: реплик владельца — {len(owner)}, ответов агента — " + (
        f"{len(turns) - len(owner)}."
    )
    if owner:
        text += f" Последняя тема: {snippet(unmarked(owner[-1]))}"
    return {"summary": marked(text)}


def memory_extract_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Записи памяти: по реплике владельца — ``fact``; по сообщению партнёра — запись со ссылкой
    на это сообщение (код делает её ``from_partner``). Без выдуманных дат."""
    items: list[dict[str, Any]] = []
    for text in payload.get("owner_turns", []):
        body = snippet(unmarked(str(text)))
        if len(body) >= 8 and len(items) < MAX_MEMORY_ITEMS:
            items.append(
                {"kind": "fact", "text": marked(body), "event_date": None, "confidence": 0.5,
                 "partner_ref": None}
            )  # fmt: skip
    for msg in payload.get("partner_messages", []):
        body = snippet(unmarked(str(msg.get("text") or "")))
        if len(body) >= 8 and len(items) < MAX_MEMORY_ITEMS:
            items.append(
                {"kind": "from_partner", "text": marked(f"Партнёр написал(а): {body}"),
                 "event_date": None, "confidence": 0.5, "partner_ref": msg.get("ref")}
            )  # fmt: skip
    return {"items": items}


def _same(a: str, b: str) -> bool:
    return " ".join(norm(unmarked(a)).split()) == " ".join(norm(unmarked(b)).split())


def memory_merge_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    existing, new = str(payload.get("existing") or ""), str(payload.get("new") or "")
    same = _same(existing, new)
    return {"same": same, "text": marked(unmarked(existing)) if same else ""}


def profile_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    texts = [unmarked(str(r.get("text") or "")) for r in payload.get("records", [])]
    texts = [t for t in texts if t][:5]
    if not texts:
        return {"profile": ""}
    return {"profile": marked("Профиль по записям памяти: " + "; ".join(texts))}


def forget_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Сводка без удалённого сведения: заглушка не переписывает текст, а заменяет сводку
    нейтральной — удалённое в ней гарантированно не остаётся (АР-37)."""
    return {"rewritten": marked("Сводка обновлена: удалённая запись памяти из неё убрана.")}


def kb_tag_answer(payload: Mapping[str, Any]) -> dict[str, Any]:
    from app.kb.tag import MAX_TOPICS, TOPICS  # ленивый импорт: app.kb.tag импортирует модели

    tags = []
    for frag in payload.get("fragments", []):
        t = norm(str(frag.get("text") or ""))
        topics = [x for x in TOPICS if _stems(re.escape(x[: max(3, len(x) - 2)])).search(t)]
        tags.append({"ref": frag.get("ref"), "topics": topics[:MAX_TOPICS], "level": None})
    return {"tags": tags}


def respond(role: str, payload: Mapping[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    """Ответ роли по схеме; неизвестная роль — ``ValueError``."""
    if role == "dialog":
        return dialog_answer(payload)
    if role == "meaning":
        return meaning_answer(payload, schema)
    simple = {
        "draft": draft_answer,
        "safety": safety_answer,
        "tone": tone_answer,
        "adapt": adapt_answer,
        "summary": summary_answer,
        "memory_extract": memory_extract_answer,
        "memory_merge": memory_merge_answer,
        "profile_summary": profile_answer,
        "summary_forget": forget_answer,
        "kb_tag": kb_tag_answer,
    }
    if role not in simple:
        raise ValueError(role)
    return simple[role](payload)


# --------------------------------------------------------------------------- поставщик


def _payload(messages: Sequence[ChatMessage]) -> dict[str, Any]:
    if not messages:
        raise LLMBadOutput("заглушка: нет входа")
    try:
        data = json.loads(messages[-1].content)
    except json.JSONDecodeError as exc:
        raise LLMBadOutput("заглушка: вход не JSON") from exc
    if not isinstance(data, dict):
        raise LLMBadOutput("заглушка: вход не объект")
    return data


@dataclass(frozen=True)
class StubProvider:
    """Поставщик-заглушка (``LLMProvider``): без сети, без ключа, без случайности. Стоимость и
    токены — нули; имя модели (``stub-writer``/``stub-classifier``) видно в записях вызовов."""

    model: str = WRITER_MODEL

    async def complete_json(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        schema: Mapping[str, Any],
        max_tokens: int = 16000,
    ) -> StructuredResult:
        payload = _payload(messages)
        try:
            data = respond(role_of(schema), payload, schema)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LLMBadOutput(f"заглушка: {type(exc).__name__}") from exc
        await asyncio.sleep(0)  # точка переключения, как у настоящего вызова
        return StructuredResult(
            data=data, model=self.model, usage=Usage(), latency_s=0.0, cost_usd=0.0
        )

    async def stream_text(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 16000,
    ) -> AsyncIterator[str]:
        """Поток — только у личного чата (вход ``dialog.ordered_payload``): JSON ответа агента
        кусками, как его отдаёт модель."""
        payload = _payload(messages)
        if "dialog" not in payload:
            raise LLMBadOutput("заглушка: поток только для личного чата")
        for chunk in json_chunks(dialog_answer(payload), STREAM_CHUNK):
            await asyncio.sleep(0)
            yield chunk


def stub_providers() -> tuple[StubProvider, StubProvider]:
    """(писатель, классификатор) — как гипотеза АР-19, но без сети."""
    return StubProvider(WRITER_MODEL), StubProvider(CLASSIFIER_MODEL)

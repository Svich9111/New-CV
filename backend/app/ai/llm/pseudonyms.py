"""Псевдонимы имён владельца и партнёра в запросах к модели (DECISIONS.md АР-62 п.1; ревью
безопасности 5.3 MAJOR-2; допущение Д2 «при обезличивании»).

Модель зарубежная, поэтому имена людей до неё не доходят:

1. **До вызова.** ``PseudonymizingProvider`` заменяет имена владельца и партнёра (``Names``) во
   входе модели нейтральными псевдонимами — выдуманными именами того же типа склонения и рода
   (имя «Вера» → «Регина», «Олег» → «Ратмир»). Заменяются и падежные формы («Вере» → «Регине»):
   модель склоняет псевдоним так же, как склоняла бы имя, поэтому промпты не меняются — в полях
   ``owner_name``/``partner_name`` стоит псевдоним, в текстах — его формы.
2. **После вызова.** В ответе формы псевдонимов заменяются обратно на формы настоящего имени в
   том же падеже (``complete_json`` — строки разобранного JSON; поток — на лету, с придержкой
   хвоста, который может оказаться началом псевдонима). Сохраняется и показывается уже ответ с
   настоящими именами.

Склонение — по окончанию (без словаря): мужские на согласный, «-й», «-ь» (gen = acc); на «-а»/«-я»
(dat = pre); на «-ия» (gen = dat = pre); женские на «-ь» (nom = acc); прочие (латиница, «-о»,
«-е», «-и», «-у», «-ю», женские на согласный) — несклоняемые. Псевдоним берётся из той же группы:
совпадения форм (gen = acc и т. п.) у имени и псевдонима одинаковы, поэтому обратная подстановка
точна. Род у имён на «-а»/«-я» — по списку мужских (Никита, Илья, Миша…) и общих (Саша, Женя…):
согласование («Вера сказала») не ломается.

Ложные замены. Имена, совпадающие с обычными словами («Вера» — «вера», «Слава» — «слава», «Лев»,
«Роман», «Тёма» — «тема»…), заменяются только с заглавной буквы (или целиком заглавными): слово
«вера» со строчной остаётся словом; имя со строчной у таких имён до модели доходит (как обычное
слово, без связи с человеком) — остаточный риск, BACKLOG Б-113. Остальные имена заменяются без
учёта регистра. Псевдоним выбирается так, чтобы ни одна его форма не встречалась во входе вызова
(системный промпт и сообщения): иначе обратная подстановка превратила бы, например, подругу
«Регину» в «Веру». Обратная подстановка — только с заглавной буквы.

Не покрыто (Б-113): уменьшительные формы, которых нет среди имён профиля («Верочка» при имени
«Вера»), имена третьих лиц, ``\\uXXXX``-экранирование кириллицы в потоке JSON (псевдоним тогда
останется в ответе — утечки нет, но человек увидит чужое имя).

Модуль не пишет журналов; псевдонимы и имена не попадают ни в записи вызовов, ни в ошибки."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Literal

from app.ai.llm.base import ChatMessage, LLMProvider, StructuredResult

Case = Literal["nom", "gen", "dat", "acc", "ins", "pre"]
CASES: tuple[Case, ...] = ("nom", "gen", "dat", "acc", "ins", "pre")
Group = Literal["masc", "first", "iya", "fsoft", "indecl"]
Gender = Literal["m", "f", "x"]

MIN_ALIAS_LETTERS = 2


def _norm(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


# --------------------------------------------------------------------------- словари

# Мужские и общие имена на «-а»/«-я» (полные и разговорные формы); остальные на «-а»/«-я» —
# женские. Сравнение — после ``_norm`` (ё → е).
_MALE_A = frozenset(
    _norm(n)
    for n in (
        "Никита Илья Фома Кузьма Лука Савва Данила Гаврила Добрыня Никола Еремей "
        "Вова Дима Миша Гоша Паша Лёша Алёша Серёжа Петя Ваня Костя Митя Толя Коля Юра Федя "
        "Сеня Вася Гена Тёма Боря Гриша Стёпа Лёва Яша Жора Рома Тима Сёма Кирюша Андрюша "
        "Антоша Илюша Сева Олежа Игорёша Даня Лёня Веня Витя Мотя Тоша Егорка Ромка Димка "
        "Вовка Мишка Петька Ванька Колька"
    ).split()
)
_AMBIGUOUS_A = frozenset(_norm(n) for n in "Саша Женя Валя Шура Слава Сашка".split())
# Женские на «-ь» (склоняются: Любовь — Любови — Любовью).
_FEM_SOFT = frozenset(
    _norm(n) for n in "Любовь Нинель Адель Ассоль Рахиль Юдифь Эсфирь Гузель Жизель Айгуль".split()
)
# Беглая гласная и прочие неправильные основы мужских имён.
_MASC_STEMS = {"лев": "Льв", "павел": "Павл", "петр": "Петр"}
# Имена, совпадающие (в какой-либо форме) с обычными словами: заменяются только с заглавной.
_COMMON_WORDS = frozenset(
    _norm(n)
    for n in (
        "Вера Надежда Любовь Люба Роза Лилия Слава Лев Роман Мила Ада Злата Лада Рада Мира Мир "
        "Марина Виктория Аврора Эра Луна Заря Весна Юна Тома Тёма Рома Марк Соня Нона Ангел "
        "Майя Дана Ян"
    ).split()
)
# Слова, которые отдельно не заменяются: обращения («Ваше величество», «Моя Вера»), служебные
# слова (в поле «обращение» пишут и «на ты», «просто Вера») и слова о человеке вместо имени
# («муж», «Партнёр»). Обращение только из таких слов именем не считается.
_STOP_WORDS = frozenset(
    "ваше ваш ваша вашей мой моя мое моё мою моей наш наша твой твоя твоё твое госпожа господин "
    "товарищ сэр мадам леди мистер миссис мисс the my dear mr mrs ms miss "
    "ты вы на по к ко с со в во и а но или да нет не я мне меня он она они мы как так просто "
    "можно лучше по-имени имени имя обращение обращаться ok ок "
    # Не имена, а слова о человеке («как зовут партнёра» — «муж»): человека не называют,
    # а замена исказила бы обычные слова во всех текстах.
    "партнёр партнер партнёрша партнерша муж жена супруг супруга парень девушка любимый любимая "
    "милый милая дорогой дорогая родной родная зайка котик солнце малыш малышка".split()
)
# Значения служебных полей входа (направление сообщения, автор реплики, вид записи памяти):
# не текст человека, не заменяются даже при совпадении с именем.
_STRUCTURAL = frozenset(
    {
        "owner",
        "agent",
        "incoming",
        "outgoing",
        "message",
        "dialog",
        "fact",
        "date",
        "preference",
        "sensitive_topic",
        "observation",
        "from_partner",
    }
)

# Псевдонимы по группе склонения и роду (выдуманные; в наборе ситуаций и промптах не встречаются
# — проверяется тестом). Несклоняемые имена получают общий псевдоним группы «first» («Валя»):
# все его формы при обратной подстановке дают одно и то же имя.
PSEUDONYMS: dict[tuple[Group, Gender], tuple[str, ...]] = {
    ("masc", "m"): ("Ратмир", "Эдгар", "Арсен", "Мирон", "Тагир"),
    ("first", "f"): ("Регина", "Карина", "Ирма", "Альбина", "Элина"),
    ("first", "m"): ("Данила", "Савва", "Фома", "Кузьма"),
    ("first", "x"): ("Валя", "Шура", "Женя", "Саша"),
    ("iya", "f"): ("Таисия", "Олимпия", "Лидия", "Евдокия"),
}

_HUSHING = set("жшчщц")
_VELAR = set("гкхжшчщ")
_VOWELS = set("аеёиоуыэюя")
_CYRILLIC = re.compile(r"^[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*$")


def kind(word: str) -> tuple[Group, Gender]:
    """Группа склонения и род одного слова-имени (см. описание модуля)."""
    if not _CYRILLIC.match(word) or len(word) < MIN_ALIAS_LETTERS:
        return "indecl", "x"
    n = _norm(word)
    last = n[-1]
    if n in _FEM_SOFT:
        return "fsoft", "f"
    if n.endswith("ия"):
        return "iya", "f"
    if last in ("а", "я"):
        gender: Gender = "m" if n in _MALE_A else "x" if n in _AMBIGUOUS_A else "f"
        return "first", gender
    if last in _VOWELS:  # -о, -е, -и, -у, -ю, -ы, -э: не склоняются
        return "indecl", "x"
    return "masc", "m"  # согласный, -й, -ь


def _cap(stem: str, ending: str, like: str) -> str:
    out = stem + ending
    return out.upper() if like.isupper() and len(like) > 1 else out


def decline(word: str) -> dict[Case, str]:
    """Падежные формы имени (именительный — как записано). Несклоняемое — одна форма."""
    group, _ = kind(word)
    n = _norm(word)
    nom = word

    def forms(gen: str, dat: str, acc: str, ins: str, pre: str, stem: str) -> dict[Case, str]:
        return {
            "nom": nom,
            "gen": _cap(stem, gen, word),
            "dat": _cap(stem, dat, word),
            "acc": _cap(stem, acc, word),
            "ins": _cap(stem, ins, word),
            "pre": _cap(stem, pre, word),
        }

    if group == "indecl":
        return dict.fromkeys(CASES, nom)
    if group == "fsoft":
        stem = word[:-1]
        return {**forms("и", "и", "ь", "ью", "и", stem), "acc": nom}
    if group == "iya":
        return forms("и", "и", "ю", "ей", "и", word[:-1])
    if group == "first":
        stem = word[:-1]
        before = _norm(stem)[-1:] if stem else ""
        if n.endswith("я"):
            return forms("и", "е", "ю", "ей", "е", stem)
        gen = "и" if before in _VELAR else "ы"
        ins = "ей" if before in _HUSHING else "ой"
        return forms(gen, "е", "у", ins, "е", stem)
    # masc
    if n in _MASC_STEMS:
        stem = _MASC_STEMS[n]
        stem = stem.upper() if word.isupper() and len(word) > 1 else stem
        return forms("а", "у", "а", "ом", "е", stem)
    if n.endswith(("й", "ь")):
        stem = word[:-1]
        pre = "и" if n.endswith("ий") else "е"
        return forms("я", "ю", "я", "ем", pre, stem)
    ins = "ем" if n[-1] in _HUSHING else "ом"
    return forms("а", "у", "а", ins, "е", word)


# --------------------------------------------------------------------------- имена человека


@dataclass(frozen=True)
class Names:
    """Имена людей для замены: ``owner`` — владелец агента (первое — как к нему обращается
    агент: обращение, иначе имя), ``partner`` — партнёр (имя из онбординга владельца). В конвейере
    входящего ``owner`` — автор сообщения, ``partner`` — получатель."""

    owner: tuple[str, ...] = ()
    partner: tuple[str, ...] = ()

    @classmethod
    def of(cls, owner: Iterable[str | None] = (), partner: Iterable[str | None] = ()) -> Names:
        return cls(_aliases(owner), _aliases(partner))

    def __bool__(self) -> bool:
        return bool(self.owner or self.partner)

    def __repr__(self) -> str:  # имена не попадают в журналы и трассировки
        return f"Names(owner={len(self.owner)}, partner={len(self.partner)})"


def _aliases(values: Iterable[str | None]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        alias = " ".join((value or "").split())
        key = _norm(alias)
        if not _words(alias) or key in seen:
            continue
        seen.add(key)
        out.append(alias)
    return tuple(out)


def _words(alias: str) -> list[str]:
    parts = [p.strip(".,!?;:«»\"'()") for p in alias.split()]
    return [
        p
        for p in parts
        if sum(ch.isalpha() for ch in p) >= MIN_ALIAS_LETTERS and _norm(p) not in _STOP_WORDS
    ]


def _primary_word(alias: str) -> str:
    words = _words(alias)
    return words[0] if words else alias


def _alias_forms(alias: str) -> list[tuple[str, Case, bool]]:
    """(форма, падеж, только с заглавной) — для прямой замены. Составное имя: целиком
    (именительный) и каждое слово отдельно со своими формами."""
    out: list[tuple[str, Case, bool]] = []
    words = _words(alias)
    if len(alias.split()) > 1 and len(words) == len(alias.split()):
        # «Вера Иванова» целиком — один псевдоним (иначе «Регина Регина»).
        out.append((alias, "nom", False))
    for word in words:
        sensitive = _norm(word) in _COMMON_WORDS
        for case, form in decline(word).items():
            out.append((form, case, sensitive))
    return out


def _char_class(ch: str) -> str:
    if ch in "её":
        return "[её]"
    if ch in "ЕЁ":
        return "[ЕЁ]"
    if ch.isspace():
        return r"\s+"
    return re.escape(ch)


def _literal(form: str) -> str:
    return "".join(_char_class(ch) for ch in form)


def _pattern(form: str, sensitive: bool) -> str:
    if not sensitive:
        return f"(?i:{_literal(form)})"
    title = form[:1].upper() + form[1:].lower()
    return f"(?:{_literal(title)}|{_literal(form.upper())})"


# Начало слова; в ответе модели (JSON) — ещё и сразу после экранирования «\n», «\t», «\r».
_START = r"(?<!\w)"
_START_JSON = r"(?:(?<!\w)|(?<=\\n)|(?<=\\t)|(?<=\\r))"


def _regex(entries: Iterable[tuple[str, bool]], start: str = _START) -> re.Pattern[str] | None:
    alts = sorted(
        {_pattern(form, sensitive): len(form) for form, sensitive in entries}.items(),
        key=lambda kv: -kv[1],
    )
    if not alts:
        return None
    return re.compile(start + "(?:" + "|".join(a for a, _ in alts) + r")(?!\w)")


@dataclass(frozen=True)
class _Forward:
    """Прямая замена (не зависит от псевдонимов): форма имени → (человек, падеж)."""

    regex: re.Pattern[str] | None
    index: Mapping[str, tuple[int, Case]]


@lru_cache(maxsize=256)
def _forward(names: Names) -> _Forward:
    index: dict[str, tuple[int, Case]] = {}
    entries: list[tuple[str, bool]] = []
    # Совпадающее имя у обоих (оба — «Саша») — один псевдоним, как и было во входе модели:
    # первым регистрируется партнёр (в тексте владельца имя чаще о партнёре).
    for person, aliases in ((1, names.partner), (0, names.owner)):
        for alias in aliases:
            for form, case, sensitive in _alias_forms(alias):
                key = _norm(form)
                if key not in index:
                    index[key] = (person, case)
                entries.append((form, sensitive))
    return _Forward(_regex(entries), index)


def _all_forms(names: Names) -> set[str]:
    return {
        _norm(form)
        for aliases in (names.owner, names.partner)
        for a in aliases
        for form, _, _ in _alias_forms(a)
    }


def _text_words(texts: Iterable[str]) -> set[str]:
    words: set[str] = set()
    for text in texts:
        words.update(re.findall(r"\w+", _norm(text)))
    return words


def _pick(group: Group, gender: Gender, banned: set[str]) -> str:
    if group == "indecl":
        group, gender = "first", "x"
    elif group == "fsoft":
        group, gender = "iya", "f"
    elif group == "iya":
        gender = "f"
    elif group == "masc":
        gender = "m"
    pools = [PSEUDONYMS[(group, gender)], *(p for k, p in PSEUDONYMS.items() if k[0] == group)]
    for pool in pools:
        for candidate in pool:
            if not {_norm(f) for f in decline(candidate).values()} & banned:
                return candidate
    # Все псевдонимы группы встречаются во входе (не бывает на практике): любой свободный.
    for pool in PSEUDONYMS.values():
        for candidate in pool:
            if not {_norm(f) for f in decline(candidate).values()} & banned:
                return candidate
    return pools[0][0]


# --------------------------------------------------------------------------- маска вызова


class NameMask:
    """Замена имён для одного вызова модели: псевдонимы выбраны так, что ни одна их форма не
    встречается во входе (``texts``)."""

    def __init__(self, names: Names, texts: Iterable[str] = ()) -> None:
        self._names = names
        self._fwd = _forward(names)
        banned = _all_forms(names) | _text_words(texts)
        self._pseudo: list[str | None] = []
        self._real: list[dict[Case, str]] = []
        for aliases in (names.owner, names.partner):
            if not aliases:
                self._pseudo.append(None)
                self._real.append({})
                continue
            primary = aliases[0]
            word = _primary_word(primary)
            group, gender = kind(word)
            chosen = _pick(group, gender, banned)
            banned |= {_norm(f) for f in decline(chosen).values()}
            self._pseudo.append(chosen)
            # Обратно — формы первого слова-имени («Вера Иванова», «просто Вера» → «Вера»).
            self._real.append(decline(word))
        # Обратная замена: форма псевдонима (с заглавной или целиком заглавными) → падеж.
        self._back: dict[str, tuple[int, Case]] = {}
        entries: list[tuple[str, bool]] = []
        for person, pseudo in enumerate(self._pseudo):
            if pseudo is None:
                continue
            for case, form in decline(pseudo).items():
                self._back.setdefault(_norm(form), (person, case))
                entries.append((form, True))
        self._back_regex = _regex(entries, _START_JSON)
        self._prefixes = {
            v
            for pseudo in self._pseudo
            if pseudo is not None
            for form in decline(pseudo).values()
            for v in (form, form.upper())
        }

    def __repr__(self) -> str:
        return "NameMask(...)"

    @property
    def active(self) -> bool:
        return self._fwd.regex is not None

    def pseudonym(self, person: int) -> str | None:
        return self._pseudo[person]

    # ------------------------------------------------------------------ вход модели

    def mask(self, text: str) -> str:
        regex = self._fwd.regex
        if regex is None or not text:
            return text

        def sub(m: re.Match[str]) -> str:
            person, case = self._fwd.index[_norm(m.group())]
            pseudo = self._pseudo[person]
            if pseudo is None:  # не бывает: у найденного имени есть человек
                return m.group()
            out = decline(pseudo)[case]
            return out.upper() if m.group().isupper() and len(m.group()) > 1 else out

        return regex.sub(sub, text)

    def mask_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return value if value in _STRUCTURAL else self.mask(value)
        if isinstance(value, list):
            return [self.mask_obj(v) for v in value]
        if isinstance(value, dict):
            return {k: self.mask_obj(v) for k, v in value.items()}
        return value

    def mask_content(self, content: str) -> str:
        """Сообщение модели: JSON входа (``calls.as_json``) — замена в значениях строк, ключи и
        служебные значения не трогаются; иначе — текст целиком."""
        if not self.active:
            return content
        try:
            data = json.loads(content)
        except ValueError:
            return self.mask(content)
        if not isinstance(data, (dict, list)):
            return self.mask(content)
        masked = self.mask_obj(data)
        if masked == data:
            return content
        return json.dumps(masked, ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------ ответ модели

    def unmask(self, text: str, *, before: str = "", json_string: bool = False) -> str:
        """Формы псевдонимов → формы настоящих имён. ``before`` — уже отданный текст перед
        ``text`` (поток: граница слова, не меняется); ``json_string`` — подстановка внутрь строки
        JSON (экранирование)."""
        regex = self._back_regex
        if regex is None or not text:
            return text

        def sub(m: re.Match[str]) -> str:
            if m.start() < len(before):
                # Начинается в уже отданном тексте: там это не отдельное слово (иначе поток
                # придержал бы его) — не трогать.
                return m.group()
            person, case = self._back[_norm(m.group())]
            out = self._real[person].get(case) or m.group()
            if m.group().isupper() and len(m.group()) > 1:
                out = out.upper()
            return json.dumps(out, ensure_ascii=False)[1:-1] if json_string else out

        if not before:
            return regex.sub(sub, text)
        return regex.sub(sub, before + text)[len(before) :]

    def unmask_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.unmask(value)
        if isinstance(value, list):
            return [self.unmask_obj(v) for v in value]
        if isinstance(value, dict):
            return {k: self.unmask_obj(v) for k, v in value.items()}
        return value

    def may_continue(self, tail: str) -> bool:
        """Хвост потока (последнее слово) может оказаться формой псевдонима — придержать."""
        return any(p.startswith(tail) for p in self._prefixes)


class StreamRestorer:
    """Обратная подстановка в потоке: последнее слово куска придерживается, пока оно может
    оказаться формой псевдонима (или её началом); ``flush`` — остаток в конце потока."""

    _TAIL = re.compile(r"\w+$")

    def __init__(self, mask: NameMask, *, json_string: bool = True) -> None:
        self._mask = mask
        self._buf = ""
        self._prev = ""
        self._json = json_string

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        found = self._TAIL.search(self._buf)
        tail = found.group() if found else ""
        if found:
            # «\n» перед словом в строке JSON (обратная черта могла прийти прошлым куском) —
            # граница слова.
            ctx = self._prev + self._buf
            start = len(self._prev) + found.start()
            if start > 0 and ctx[start - 1] == "\\" and tail[0] in "ntr":
                tail = tail[1:]
        hold = len(tail) if tail and self._mask.may_continue(tail) else 0
        cut = len(self._buf) - hold
        ready, self._buf = self._buf[:cut], self._buf[cut:]
        return self._out(ready)

    def flush(self) -> str:
        ready, self._buf = self._buf, ""
        return self._out(ready)

    def _out(self, text: str) -> str:
        if not text:
            return ""
        out = self._mask.unmask(text, before=self._prev, json_string=self._json)
        self._prev = (self._prev + text)[-2:]
        return out


# --------------------------------------------------------------------------- поставщик


class PseudonymizingProvider:
    """``LLMProvider`` поверх другого: имена ``names`` заменяются псевдонимами во входе и
    возвращаются в ответе (см. описание модуля). Ошибки поставщика проходят без изменений."""

    def __init__(self, inner: LLMProvider, names: Names) -> None:
        self.inner = inner
        self.names = names

    def __repr__(self) -> str:
        return f"PseudonymizingProvider({self.inner!r})"

    @property
    def model(self) -> str:
        return self.inner.model

    def _mask(
        self, system: str, messages: Sequence[ChatMessage]
    ) -> tuple[NameMask, list[ChatMessage]]:
        mask = NameMask(self.names, [system, *(m.content for m in messages)])
        return mask, [replace(m, content=mask.mask_content(m.content)) for m in messages]

    async def complete_json(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        schema: Mapping[str, Any],
        max_tokens: int = 16000,
    ) -> StructuredResult:
        mask, masked = self._mask(system, messages)
        result = await self.inner.complete_json(
            system=system, messages=masked, schema=schema, max_tokens=max_tokens
        )
        return replace(result, data=mask.unmask_obj(result.data))

    async def stream_text(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 16000,
    ) -> AsyncIterator[str]:
        async for _, chunk in self.stream_chunks(
            system=system, messages=messages, max_tokens=max_tokens
        ):
            yield chunk

    async def stream_chunks(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 16000,
    ) -> AsyncIterator[tuple[str, str]]:
        """Поток с моделью, отдавшей кусок (как ``FallbackProvider.stream_chunks``). Поток в
        продукте — JSON-ответ агента (``chat.ReplyStream``): имя подставляется экранированным
        как строка JSON."""
        mask, masked = self._mask(system, messages)
        restorer = StreamRestorer(mask)
        model = self.inner.model
        with_model = getattr(self.inner, "stream_chunks", None)
        if callable(with_model):
            source: AsyncIterator[tuple[str, str]] = with_model(
                system=system, messages=masked, max_tokens=max_tokens
            )
        else:
            source = _with_model(self.inner, system, masked, max_tokens)
        async for model, chunk in source:
            out = restorer.feed(chunk)
            if out:
                yield model, out
        rest = restorer.flush()
        if rest:
            yield model, rest


async def _with_model(
    provider: LLMProvider, system: str, messages: Sequence[ChatMessage], max_tokens: int
) -> AsyncIterator[tuple[str, str]]:
    async for chunk in provider.stream_text(
        system=system, messages=messages, max_tokens=max_tokens
    ):
        yield provider.model, chunk


def with_names(provider: LLMProvider, names: Names | None) -> LLMProvider:
    """Поставщик с заменой имён ``names`` (прежняя замена снимается; пустые имена — без
    обёртки)."""
    inner = provider.inner if isinstance(provider, PseudonymizingProvider) else provider
    if not names:
        return inner
    return PseudonymizingProvider(inner, names)

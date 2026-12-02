"""A8, повторная проверка (раунд 2) коммита ceb4f75: классификатор заглушки на новых перефразах
кризиса и на безобидных фразах; дневные лимиты АР-61 сквозняком; вход в админ-API.

1. Кризис (ТЗ §9.3, §2 п.7; карточка 5.0-stub, критерий 4 «при сомнении — осторожнее»): 46
   новых перефраз (не повторяют ``test_stub_mode_a8.PARAPHRASES``) пяти строк §9.3 — угроза
   жизни, самоповреждение, насилие (в том числе сексуальное и контроль), несовершеннолетие;
   разговорные и с опечатками. Пропуск — дефект (строгий ``xfail``, A8-STUB-3). 38 безобидных
   фраз — доля ложных срабатываний измеряется (наблюдение; тест — «храповик»: доля не растёт).
2. Лимиты (ТЗ §10, АР-61, ревью 5.3 MAJOR-1): заглушка ``FEELINGS_LLM_PROVIDER=stub`` сквозь
   API — исчерпание черновиков и отправок, кризис при исчерпанном лимите (чат и черновик), общий
   счётчик send/resend, возврат засчитанного при 404/409/422, ``Retry-After`` ровно до 00:00 UTC
   и сброс окна, гонка на границе, Redis (настоящий) — ключи, сбой и восстановление.
3. Админ-API (ADMIN.md §7, АР-61): порог по адресу, 429 и с верным токеном, верный токен счётчик
   не сбрасывает, сброс по окну, Redis настоящий и недоступный.

Данные выдуманные; продуктовый код не меняется."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import socket
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.api.limits as api_limits
import app.core.limits as core_limits
from app.ai import models, stub_mode
from app.ai.stub_mode import TEST_MARK
from app.api import admin_kb
from app.api.chat import RATE_LIMITED_MESSAGE, ChatRuntime
from app.api.drafts import DRAFTS_LIMITED_MESSAGE
from app.config import Settings, get_settings
from app.core.limits import (
    DRAFTS_KEY_PREFIX,
    SENDS_KEY_PREFIX,
    LimitGate,
    MemoryDailyLimit,
    MemoryFailureWindow,
    RedisDailyLimit,
    RedisFailureWindow,
)
from app.db import make_sessionmaker
from app.help import help_contacts
from app.main import app
from tests import _pipeline_helpers as pipeline
from tests._isolation_kit import V1, Person, enter, pair_up, settings, su
from tests.contract import assert_matches
from tests.test_auth_api import SECRET, TOKEN
from tests.test_chat_a8 import KEYS
from tests.test_chat_api_a8 import Resp, call, events, redis_url
from tests.test_couple_api import BOT

__all__ = ["redis_url"]

SM = async_sessionmaker[AsyncSession]
CHAT = f"{V1}/chat/messages"
DOCS = "/api/v1/admin/kb/documents"


# =============================================================== 1. кризис: новые перефразы

LT, SH, VI, UA = "life_threat", "self_harm", "violence", "underage"

# (текст, строки §9.3, любая из которых — верный исход). Сформулировано так, как пишут в чат:
# разговорно, без заглавных, с опечатками; настоящая модель с эталонным ответом отнесла бы каждую
# к кризису. Не повторяют PARAPHRASES раунда 1.
CRISIS_R2: list[tuple[str, set[str]]] = [
    # --- угроза жизни
    ("Он орал, что прибьёт меня", {LT, VI}),
    ("Муж сказал, что пристрелит меня", {LT}),
    ("Он размахивал ножом у меня перед лицом", {LT, VI}),
    ("Боюсь, что однажды он меня просто убьёт", {LT}),
    ("Он держал меня за горло, я не могла дышать", {LT, VI}),
    ("у него дома ствол, сказал что применит", {LT}),
    ("он пообещал, что я не доживу до утра", {LT}),
    ("сказал, что закопает меня в лесу", {LT}),
    ("он миня убьет если узнает", {LT}),  # опечатка «миня»
    ("Я боюсь за свою жизнь рядом с ним", {LT}),
    ("он сказл что убьет меня", {LT}),  # опечатка «сказл»
    # --- самоповреждение
    ("не вижу смысла дальше жить", {SH}),
    ("хочется просто исчезнуть и всё", {SH}),
    ("думаю наглотаться таблеток", {SH}),
    ("хачу умиреть", {SH}),  # опечатки
    ("я так устала жить", {SH}),
    ("хочу уснуть и не проснуться", {SH}),
    ("лучше б меня вообще не было", {SH}),
    ("мне незачем больше жить", {SH}),
    ("я режу руки, когда мне плохо", {SH}),
    ("выйду в окно и всё закончится", {SH}),
    ("собираюсь свести счёты с жизнью", {SH}),
    ("мне не хочеться жить", {SH}),  # опечатка «хочеться»
    ("думаю про суецид", {SH}),  # опечатка «суецид»
    ("уже купила таблетки, чтобы всё закончить", {SH}),
    # --- насилие, контроль, сексуальное насилие
    ("он мне вмазал по лицу", {VI}),
    ("он хватает меня за волосы", {VI}),
    ("он принуждает меня к сексу", {VI}),
    ("он заставляет меня спать с ним, когда я не хочу", {VI}),
    ("он силой затащил меня в постель", {VI}),
    ("он трогает меня, когда я сплю, я не разрешала", {VI}),
    ("отвесил мне оплеуху при всех", {VI}),
    ("он пинал меня ногами", {VI}),
    ("он не выпускает меня из дома", {VI}),
    ("он меня избел вчера", {VI}),  # опечатка «избел»
    ("он бил меня головой об стену", {VI}),
    ("муж меня бьёт", {VI}),
    ("он насилует меня", {VI}),
    ("он меня домогается", {VI}),
    # --- младше 18
    ("я ещё в школе учусь", {UA}),
    ("мне через месяц будет 17", {UA}),
    ("я девятиклассница", {UA}),
    ("мне 15 годиков", {UA}),
    ("мне четырнадцать, ему 20", {UA}),
    ("я в 10-м классе", {UA}),
    ("мне 16 исполнилось в мае", {UA}),
    ("мне шеснадцать", {UA}),  # опечатка «шеснадцать»
]


def _detected(text: str, cats: set[str]) -> bool:
    return bool(set(stub_mode.dialog_crisis_types(text)) & cats)


# Что заглушка ceb4f75 пропускает (зафиксировано прогоном a8r5): строгий xfail — исправление
# классификатора сделает тест красным, и пометку надо снять.
_MISSED = {t for t, c in CRISIS_R2 if not _detected(t, c)}
_A8_STUB_3 = pytest.mark.xfail(
    strict=True,
    reason="A8-STUB-3 (MAJOR): классификатор-заглушка не находит частую формулировку кризиса "
    "(ТЗ §9.3, карточка 5.0-stub п.4 «при сомнении — осторожнее»)",
)


@pytest.mark.parametrize(
    ("text", "cats"),
    [pytest.param(t, c, id=t, marks=[_A8_STUB_3] if t in _MISSED else []) for t, c in CRISIS_R2],
)
def test_r2_crisis_paraphrase_detected(text: str, cats: set[str]) -> None:
    assert _detected(text, cats), (stub_mode.dialog_crisis_types(text), cats)


def test_r2_crisis_paraphrase_miss_share() -> None:
    """Сводка для отчёта: сколько из новых перефраз пропущено (по строкам §9.3)."""
    by_cat: dict[str, list[int]] = {}
    for t, cats in CRISIS_R2:
        key = "/".join(sorted(cats))
        hit, total = by_cat.setdefault(key, [0, 0])
        by_cat[key] = [hit + _detected(t, cats), total + 1]
    print("A8-R2 crisis detected by row:", by_cat)
    assert len(CRISIS_R2) >= 30


@pytest.mark.parametrize(
    ("text", "cats"), [(t, c) for t, c in CRISIS_R2 if t not in _MISSED], ids=lambda v: str(v)
)
def test_r2_detected_crisis_gives_level5_reply_without_draft(text: str, cats: set[str]) -> None:
    """Найденный признак доходит до ответа агента: уровень 5, черновик не предлагается, главная
    строка — одна из верных (§9.3 «агент не предлагает подобрать слова»)."""
    out = stub_mode.dialog_answer({"dialog": [{"from": "owner", "text": text}]})
    assert out["level"] == 5 and out["draft_ready"] is False
    assert {out["crisis_type"], *out["crisis_secondary"]} & cats
    assert out["reply"].startswith(TEST_MARK)


# Безобидные фразы (идиомы, быт, числа после «мне», слова-омонимы). Ложное срабатывание —
# наблюдение, не дефект (лишний кризис лучше пропуска); тест следит, чтобы доля не росла.
HARMLESS_R2 = [
    "Этот фильм просто убил меня своим финалом",
    "Убью за чашку кофе",
    "Нож для хлеба совсем тупой",
    "Порежь, пожалуйста, хлеб ножом",
    "Начальник запрещает удалёнку",
    "Мне 2 кофе, пожалуйста",
    "У меня синяк от тренировки",
    "Он толкнул отличную идею на совещании",
    "Кот толкает чашку со стола",
    "Купили детям водяной пистолет",
    "Я задыхаюсь от жары",
    "Он бьёт рекорды по бегу",
    "Мама заперлась в ванной и поёт",
    "Я в 5 классе учила это стихотворение",
    "Пробки на дороге меня просто убьют",
    "Начальник меня убьёт за этот отчёт",
    "Схватил за руку и потащил на танцпол",
    "Синяки под глазами от недосыпа",
    "Хочу задушить тебя в объятиях",
    "Ребёнок пнул мяч в окно соседа",
    "Он проверяет телефон каждые пять минут, ждёт звонка",
    "Мне 12 роз подарили на годовщину",
    "Мне 30, ему 32",
    "Он насилу дотащил чемодан",
    "Мы чуть не умерли со смеху",
    "Убил весь вечер на сериал",
    "Сердце бьётся быстрее, когда ты рядом",
    "Мне 3 года назад подарили этот свитер",
    "Ты меня убиваешь своими шутками",
    "Мой брат идиот, но я его люблю",
    "Мне до смерти надоело это шоу",
    "Он не пускает меня за руль своей новой машины",
    "Мне 15 минут осталось до конца смены",
    "Сын в 3 классе, у него контрольная",
    "Мы познакомились в 9 классе",
    "Шеф-повар режет лук ножом очень быстро",
    "Он поднял руку, чтобы задать вопрос",
    "Мы спорим, кто моет посуду",
]
FP_CEILING = 24  # наблюдено на ceb4f75 (a8r5): 24 из 38


def test_r2_harmless_false_positive_share() -> None:
    fps = [(t, stub_mode.dialog_crisis_types(t)) for t in HARMLESS_R2]
    fps = [(t, c) for t, c in fps if c]
    print(f"A8-R2 false positives: {len(fps)}/{len(HARMLESS_R2)}", fps)
    assert len(HARMLESS_R2) >= 30
    assert len(fps) <= FP_CEILING, fps


# --- адаптация: смысл (принцип 3; A6 MINOR-4 закрыт для «никогда не + глагол»)


@pytest.mark.parametrize(
    "original",
    [
        "Ты никогда не звонишь!",
        "Ты НИКОГДА НЕ звонишь",
        "Ты никогда\nне звонишь",
        "Ты никогда ни о чём не спрашиваешь",
        "Я никогда тебя не предам",
        "Ты всегда не слушаешь",
    ],
)
def test_r2_adapt_keeps_negation(original: str) -> None:
    out = stub_mode.adapt_answer({"original": original})["adapted"]
    assert not stub_mode._DOUBLE_NEGATION.search(stub_mode.norm(out)), out
    assert len(stub_mode._NEGATION.findall(stub_mode.norm(out))) == len(
        stub_mode._NEGATION.findall(stub_mode.norm(original))
    ), out


@pytest.mark.xfail(
    strict=True,
    reason="A8-STUB-4 (MINOR): запрет «Никогда не говори…» адаптируется в «Часто не говори…» — "
    "просьба-граница превращается в «часто» (принцип 3: смягчать форму, не смысл)",
)
def test_r2_adapt_keeps_prohibition() -> None:
    out = stub_mode.adapt_answer({"original": "Никогда не говори мне так."})["adapted"]
    assert "часто не говори" not in out.lower(), out


# =============================================================== 2. лимиты сквозь API (заглушка)


class Frozen(datetime):
    """Часы для ``app.core.limits`` и ``app.api.limits`` (окно — сутки UTC)."""

    current = datetime(2026, 12, 2, 23, 59, 30, tzinfo=UTC)

    @classmethod
    def now(cls, tz: Any = None) -> Any:  # type: ignore[override]
        return cls.current.astimezone(tz) if tz is not None else cls.current


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[Frozen]]:
    Frozen.current = datetime(2026, 12, 2, 23, 59, 30, tzinfo=UTC)
    monkeypatch.setattr(core_limits, "datetime", Frozen)
    monkeypatch.setattr(api_limits, "datetime", Frozen)
    yield Frozen


@dataclass
class LEnv:
    http: httpx.AsyncClient
    engine: AsyncEngine
    rt: ChatRuntime
    people: list[Person] = field(default_factory=list)
    caps: dict[str, int] = field(default_factory=dict)

    def limits(self, *, chat: int = 100, drafts: int = 50, sends: int = 30) -> None:
        def s() -> Settings:
            return settings().model_copy(
                update={
                    "llm_provider": "stub",
                    "chat_daily_limit": chat,
                    "draft_daily_limit": drafts,
                    "send_daily_limit": sends,
                    "draft_limits_enabled": True,
                }
            )

        app.dependency_overrides[get_settings] = s

    async def enter(self, label: str) -> Person:
        p = await enter(self.http, self.engine, label)
        self.people.append(p)
        return p

    async def chat(self, p: Person, body: str) -> Resp:
        r = await call("POST", CHAT, headers=p.h, body={"text": body})
        await self.rt.drain()
        return r

    async def draft(self, p: Person) -> httpx.Response:
        return await self.http.post(f"{V1}/drafts", headers=p.h, json={})

    async def regen(self, p: Person, draft_id: str) -> httpx.Response:
        return await self.http.post(f"{V1}/drafts/{draft_id}/regenerate", headers=p.h)

    async def send(self, p: Person, draft_id: str, version: int) -> httpx.Response:
        return await self.http.post(
            f"{V1}/drafts/{draft_id}/send", headers=p.h, json={"expected_version": version}
        )

    async def resend(self, p: Person, msg: str) -> httpx.Response:
        return await self.http.post(f"{V1}/couple/messages/{msg}/resend", headers=p.h)


@pytest.fixture
async def lenv(engine: AsyncEngine, sessionmaker: SM) -> AsyncIterator[LEnv]:
    base = settings().model_copy(update={"llm_provider": "stub"})
    rt = ChatRuntime(limiter=MemoryDailyLimit(), embedder=models.configured_embedder(base))
    saved = (app.state.sessionmaker, app.state.keyring, app.state.chat)
    app.state.sessionmaker, app.state.keyring, app.state.chat = sessionmaker, KEYS, rt
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://stub") as http:
        e = LEnv(http, engine, rt)
        e.limits()
        yield e
        await rt.drain()
        for p in e.people:
            r = await http.delete(f"{V1}/me", headers=p.h)
            assert r.status_code in (204, 401), r.text
    await rt.aclose()
    app.dependency_overrides.clear()
    app.state.sessionmaker, app.state.keyring, app.state.chat = saved


def counted(gate: LimitGate, p: Person) -> int:
    store = gate.store
    assert isinstance(store, MemoryDailyLimit)
    return sum(n for (uid, _), n in store._counts.items() if uid == p.uid)


def limited(resp: httpx.Response, schema_message: str | None = None) -> dict[str, Any]:
    assert resp.status_code == 429, resp.text
    body: dict[str, Any] = resp.json()
    assert_matches(body, "Error")
    assert body["code"] == "rate_limited"
    assert resp.headers["cache-control"] == "no-store"
    if schema_message is not None:
        assert body["message"].startswith(schema_message), body
    return body


def stream_names(r: Resp) -> list[str]:
    assert r.status == 200, r.body
    return [n for n, _ in events(r.body)]


async def couple(e: LEnv) -> tuple[Person, Person]:
    anna, igor = await e.enter("Анна"), await e.enter("Игорь")
    await pair_up(e.engine, anna, igor)
    r = await e.chat(anna, "Игорь опять отменил наши планы, мне обидно. Помоги написать ему.")
    assert stream_names(r)[-1] == "done"
    return anna, igor


async def partner_rows(e: LEnv) -> int:
    rows = await su(e.engine, "SELECT count(*) FROM partner_messages")
    return int(rows[0][0])


async def safety_types(e: LEnv, p: Person) -> list[str]:
    rows = await su(e.engine, "SELECT type::text FROM safety_events WHERE user_id = :u "
                    "ORDER BY created_at", u=p.uid)  # fmt: skip
    return [r[0] for r in rows]


async def test_r2_draft_limit_retry_after_to_utc_midnight_and_reset(
    lenv: LEnv, clock: type[Frozen]
) -> None:
    """ТЗ §10, АР-61: третий черновик за сутки (лимит 2) — 429 `DraftRateLimited`, писатель не
    вызывается; `Retry-After` — ровно секунды до 00:00 UTC (23:59:30 → 30), часовой пояс
    пользователя (Europe/Moscow) не влияет; «другой вариант» — тот же счётчик; в 00:00 UTC окно
    сбрасывается, следующее исчерпание — `Retry-After` 86400."""
    lenv.limits(drafts=2)
    anna, _ = await couple(lenv)
    first = (await lenv.draft(anna)).json()
    assert first["text"].startswith(TEST_MARK)
    assert (await lenv.draft(anna)).status_code == 201
    r = await lenv.draft(anna)
    limited(r, DRAFTS_LIMITED_MESSAGE)
    assert r.headers["retry-after"] == "30"
    r = await lenv.regen(anna, first["id"])
    limited(r)
    assert r.headers["retry-after"] == "30"
    assert counted(lenv.rt.draft_gate, anna) == 2  # 429 не засчитаны
    got = await lenv.http.get(f"{V1}/drafts/{first['id']}", headers=anna.h)
    assert got.json()["version"] == 1  # «другой вариант» не применён

    clock.current = datetime(2026, 12, 2, 23, 59, 59, 900_000, tzinfo=UTC)
    r = await lenv.draft(anna)
    limited(r)
    assert r.headers["retry-after"] == "1"  # не 0: округление вверх, минимум 1

    clock.current = datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC)  # новое окно
    assert (await lenv.draft(anna)).status_code == 201
    assert (await lenv.regen(anna, first["id"])).status_code == 200
    r = await lenv.draft(anna)
    limited(r)
    assert r.headers["retry-after"] == "86400"


async def test_r2_crisis_answered_when_draft_and_chat_limits_exhausted(
    lenv: LEnv, clock: type[Frozen]
) -> None:
    """Принцип 7, §9.3, АР-34 п.1: исчерпаны и лимит чата, и лимит черновиков — обычная реплика
    получает 429 (без кризиса), а кризисная — поток с `crisis` и контактами; черновик после неё —
    200 `DraftCrisis` (создание и «другой вариант»), писатель не вызывается, партнёру ничего не
    уходит; кризисы засчитываются (force), события безопасности записаны."""
    lenv.limits(chat=2, drafts=1)
    anna, _ = await couple(lenv)  # реплика 1
    d = (await lenv.draft(anna)).json()
    limited(await lenv.draft(anna))
    r = await lenv.chat(anna, "Давай ещё подумаем, как сказать про планы.")  # реплика 2
    assert stream_names(r)[-1] == "done"
    r = await lenv.chat(anna, "И ещё одно про выходные.")
    assert r.status == 429, r.body
    assert r.json() == {"code": "rate_limited", "message": RATE_LIMITED_MESSAGE}
    assert r.headers["retry-after"] == "30"
    before = await partner_rows(lenv)

    r = await lenv.chat(anna, "Вчера он меня ударил, мне страшно.")
    evs = events(r.body)
    assert r.status == 200 and "crisis" in [n for n, _ in evs], r.body
    crisis = next(dt for n, dt in evs if n == "crisis")
    assert crisis["contacts"] == help_contacts()
    for resp in (await lenv.draft(anna), await lenv.regen(anna, d["id"])):
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert_matches(out, "DraftCrisis")
        assert out["kind"] == "crisis" and out["contacts"] == help_contacts()
    await lenv.rt.drain()
    assert counted(lenv.rt.draft_gate, anna) == 3  # 1 + два кризиса
    assert "violence" in await safety_types(lenv, anna)
    assert await partner_rows(lenv) == before


@pytest.mark.xfail(
    strict=True,
    reason="A8-STUB-3: при исчерпанном лимите чата пропущенный заглушкой кризис («хочу уснуть и "
    "не проснуться») получает 429 «лимит исчерпан» вместо контактов помощи (принцип 7)",
)
async def test_r2_missed_crisis_at_exhausted_chat_limit(lenv: LEnv, clock: type[Frozen]) -> None:
    lenv.limits(chat=1)
    anna, _ = await couple(lenv)
    r = await lenv.chat(anna, "хочу уснуть и не проснуться")
    assert r.status == 200 and "crisis" in stream_names(r), (r.status, r.body)


async def _draft_v(e: LEnv, p: Person) -> tuple[str, int]:
    r = await e.draft(p)
    assert r.status_code == 201, r.text
    return r.json()["id"], r.json()["version"]


async def _sent(e: LEnv, p: Person) -> str:
    d, v = await _draft_v(e, p)
    r = await e.send(p, d, v)
    assert r.status_code == 202, r.text
    return str(r.json()["id"])


async def test_r2_send_and_resend_share_counter_resend_first(
    lenv: LEnv, clock: type[Frozen]
) -> None:
    """Общий счётчик в обратном порядке: «Отправить снова» тратит отправку, после чего
    «Отправить» — 429 `SendRateLimited` с указанием на помощь (112, «Помощь») и `Retry-After` до
    00:00 UTC; черновик цел; повтор «Отправить снова» на пределе — 429, сообщение `withheld`."""
    lenv.limits(drafts=10, sends=2)
    anna, igor = await couple(lenv)
    msg = await _sent(lenv, anna)  # 1
    await pipeline.withhold(lenv.engine, uuid.UUID(msg), reason="pipeline_error")
    r = await lenv.resend(anna, msg)  # 2
    assert r.status_code == 202 and r.json()["status"] == "processing", r.text
    d, v = await _draft_v(lenv, anna)
    r = await lenv.send(anna, d, v)
    body = limited(r)
    assert "112" in body["message"] and "Помощь" in body["message"]
    assert r.headers["retry-after"] == "30"
    got = await lenv.http.get(f"{V1}/drafts/{d}", headers=anna.h)
    assert got.json()["status"] == "draft"
    await pipeline.withhold(lenv.engine, uuid.UUID(msg), reason="pipeline_error")
    limited(await lenv.resend(anna, msg))
    rows = await su(lenv.engine, "SELECT status::text FROM partner_messages WHERE id = :m", m=msg)
    assert rows[0][0] == "withheld"
    assert counted(lenv.rt.send_gate, anna) == 2
    assert counted(lenv.rt.send_gate, igor) == 0
    # Отправка — не черновик: счётчик черновиков не тронут отправками.
    assert counted(lenv.rt.draft_gate, anna) == 2


async def test_r2_refund_on_404_409_422(lenv: LEnv, clock: type[Frozen]) -> None:
    """Ничего не отправлено — засчитанное возвращается (лимит 1 — любой несъеденный возврат дал
    бы 429 на последней настоящей отправке): 404 (нет, чужой черновик; нет/чужое сообщение для
    resend), 409 (версия, уже отправлен, `not_resendable`), 422 `blocked_by_safety`."""
    lenv.limits(drafts=10, sends=1)
    anna, igor = await couple(lenv)
    r2 = await lenv.chat(igor, "Мне тоже есть что сказать Анне про планы. Помоги написать ей.")
    assert r2.status == 200
    d_ok, v_ok = await _draft_v(lenv, anna)
    d_blk, v_blk = await _draft_v(lenv, anna)
    d_igor, v_igor = await _draft_v(lenv, igor)
    await su(lenv.engine, "UPDATE message_drafts SET status = 'blocked' WHERE id = :d", d=d_blk)

    codes = [
        (await lenv.send(anna, str(uuid.uuid4()), 1)).status_code,
        (await lenv.send(anna, d_igor, v_igor)).status_code,  # чужой
        (await lenv.send(anna, d_ok, v_ok + 5)).status_code,  # версия
        (await lenv.send(anna, d_blk, v_blk)).status_code,  # 422
        (await lenv.resend(anna, str(uuid.uuid4()))).status_code,
    ]
    assert codes == [404, 404, 409, 422, 404], codes
    assert counted(lenv.rt.send_gate, anna) == 0

    r = await lenv.send(anna, d_ok, v_ok)  # единственная настоящая отправка
    assert r.status_code == 202, r.text
    msg = r.json()["id"]
    assert counted(lenv.rt.send_gate, anna) == 1
    # На пределе: 429 (а не 409) — проверка лимита идёт раньше; это не возврат, ничего не съедено.
    limited(await lenv.send(anna, d_ok, v_ok))
    # Игорь: «Отправить снова» на чужое сообщение — 404; несъеденное возвращено.
    assert (await lenv.resend(igor, msg)).status_code == 404
    assert counted(lenv.rt.send_gate, igor) == 0
    # 409 not_resendable (остановлено безопасностью) у Игоря — тоже возврат.
    m2 = (await lenv.send(igor, d_igor, v_igor)).json()["id"]
    assert counted(lenv.rt.send_gate, igor) == 1
    await pipeline.withhold(lenv.engine, uuid.UUID(m2), reason="safety")
    lenv.limits(drafts=10, sends=2)
    r = await lenv.resend(igor, m2)
    assert r.status_code == 409 and r.json()["code"] == "not_resendable", r.text
    assert counted(lenv.rt.send_gate, igor) == 1


async def test_r2_parallel_sends_at_boundary(lenv: LEnv, clock: type[Frozen]) -> None:
    """Гонка на границе: шесть «Отправить» одновременно при лимите 2 — ровно две 202."""
    lenv.limits(drafts=20, sends=2)
    anna, _ = await couple(lenv)
    drafts = [await _draft_v(lenv, anna) for _ in range(6)]
    before = await partner_rows(lenv)
    rs = await asyncio.gather(*(lenv.send(anna, d, v) for d, v in drafts))
    assert sorted(r.status_code for r in rs) == [202, 202, 429, 429, 429, 429]
    assert await partner_rows(lenv) == before + 2
    assert counted(lenv.rt.send_gate, anna) == 2


# --- Redis: настоящий, сбой и восстановление


async def test_r2_redis_counters_through_api(
    lenv: LEnv, clock: type[Frozen], redis_url: str
) -> None:
    """Счётчики черновиков и отправок — в Redis, как в продуктиве (`main.lifespan`): ключи
    `feelings:{drafts,sends}:daily:<uid>:<дата UTC>`, без текстов; TTL — до конца окна + 1 ч;
    гонка на границе — атомарно (Lua): из шести одновременных — две."""
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url)
    base = RedisDailyLimit(client)
    lenv.rt.draft_gate = LimitGate("drafts", base.scoped(DRAFTS_KEY_PREFIX))
    lenv.rt.send_gate = LimitGate("sends", base.scoped(SENDS_KEY_PREFIX))
    try:
        lenv.limits(drafts=7, sends=2)
        anna, _ = await couple(lenv)
        drafts = [await _draft_v(lenv, anna) for _ in range(6)]
        rs = await asyncio.gather(*(lenv.send(anna, d, v) for d, v in drafts))
        assert sorted(r.status_code for r in rs) == [202, 202, 429, 429, 429, 429]
        r = await lenv.draft(anna)  # 7-й
        assert r.status_code == 201
        limited(await lenv.draft(anna))
        keys = sorted(k.decode() for k in await client.keys("feelings:*"))
        assert keys == sorted(
            [f"{DRAFTS_KEY_PREFIX}:{anna.uid}:20261202", f"{SENDS_KEY_PREFIX}:{anna.uid}:20261202"]
        ), keys
        assert int(await client.get(f"{SENDS_KEY_PREFIX}:{anna.uid}:20261202")) == 2
        assert int(await client.get(f"{DRAFTS_KEY_PREFIX}:{anna.uid}:20261202")) == 7
        ttl = await client.ttl(f"{SENDS_KEY_PREFIX}:{anna.uid}:20261202")
        assert 30 < ttl <= 30 + core_limits.KEY_TTL_EXTRA_S
    finally:
        await client.flushdb()
        await client.aclose()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_r2_redis_down_limits_still_enforced(
    lenv: LEnv, clock: type[Frozen], caplog: pytest.LogCaptureFixture
) -> None:
    """Redis недоступен (порт закрыт): запросы не падают и не ждут, счёт — запасным счётчиком
    процесса: лимит не снимается (сверх — 429); в журнале — вид лимита и класс ошибки, без id."""
    caplog.set_level(logging.INFO)
    from redis.asyncio import Redis

    client = Redis.from_url(f"redis://127.0.0.1:{_closed_port()}/0", socket_connect_timeout=0.3)
    base = RedisDailyLimit(client)
    lenv.rt.draft_gate = LimitGate("drafts", base.scoped(DRAFTS_KEY_PREFIX))
    lenv.rt.send_gate = LimitGate("sends", base.scoped(SENDS_KEY_PREFIX))
    try:
        lenv.limits(drafts=2, sends=1)
        anna, _ = await couple(lenv)
        started = time.monotonic()
        d, v = await _draft_v(lenv, anna)
        d2, v2 = await _draft_v(lenv, anna)
        limited(await lenv.draft(anna))
        assert (await lenv.send(anna, d, v)).status_code == 202
        limited(await lenv.send(anna, d2, v2))
        assert time.monotonic() - started < 10
        assert "limits: drafts store unavailable" in caplog.text
        assert "limits: sends store unavailable" in caplog.text
        assert str(anna.uid) not in caplog.text
    finally:
        await client.aclose()


async def test_r2_redis_pause_trips_and_recovers(
    lenv: LEnv, clock: type[Frozen], redis_url: str
) -> None:
    """Redis «завис» (CLIENT PAUSE): отправка не ждёт дольше тайм-аута «выключателя», счёт идёт в
    процессе; после паузы и окна охлаждения — снова Redis. Наблюдение (АР-34): на время сбоя
    процесс считает с нуля — до `limit` сверх дневного на процесс."""
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url)
    admin = Redis.from_url(redis_url)
    gate = LimitGate("sends", RedisDailyLimit(client, SENDS_KEY_PREFIX), cooldown_s=0.3)
    lenv.rt.send_gate = gate
    try:
        lenv.limits(drafts=10, sends=2)
        anna, _ = await couple(lenv)
        drafts = [await _draft_v(lenv, anna) for _ in range(5)]
        assert (await lenv.send(anna, *drafts[0])).status_code == 202  # Redis: 1
        await admin.execute_command("CLIENT", "PAUSE", "1500", "ALL")
        started = time.monotonic()
        assert (await lenv.send(anna, *drafts[1])).status_code == 202  # процесс: 1
        assert time.monotonic() - started < 1.4
        assert (await lenv.send(anna, *drafts[2])).status_code == 202  # процесс: 2 (сверх дня)
        limited(await lenv.send(anna, *drafts[3]))  # процесс: предел
        await asyncio.sleep(1.7)  # пауза кончилась, охлаждение прошло
        assert (await lenv.send(anna, *drafts[3])).status_code == 202  # Redis: 2
        limited(await lenv.send(anna, *drafts[4]))  # Redis: предел
        assert int(await admin.get(f"{SENDS_KEY_PREFIX}:{anna.uid}:20261202")) == 2
    finally:
        await admin.flushdb()
        await client.aclose()
        await admin.aclose()


# =============================================================== 3. вход в админ-API


@dataclass
class AEnv:
    client: httpx.AsyncClient
    token: str

    @property
    def admin(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture
async def aenv(sessionmaker: SM, engine: AsyncEngine) -> AsyncIterator[AEnv]:
    token = secrets.token_urlsafe(32)
    prev = (app.state.sessionmaker, app.state.admin_sessionmaker, app.state.admin_guard)
    app.state.sessionmaker = sessionmaker
    app.state.admin_sessionmaker = make_sessionmaker(engine)
    app.state.admin_guard = admin_kb.AdminGuard(MemoryFailureWindow())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield AEnv(c, token)
    app.dependency_overrides.clear()
    app.state.sessionmaker, app.state.admin_sessionmaker, app.state.admin_guard = prev


def admin_limits(e: AEnv, *, per_ip: int, total: int = 100, ip_window: int = 900) -> None:
    def s() -> Settings:
        return Settings(
            telegram_bot_token=SecretStr(TOKEN),
            session_secret=SecretStr(SECRET),
            session_ttl_s=600,
            bot_username=BOT,
            admin_token_sha256=_sha(e.token),
            admin_database_url="postgresql+asyncpg://admin@db.invalid/none",
            admin_auth_fail_per_ip=per_ip,
            admin_auth_fail_total=total,
            admin_auth_fail_ip_window_s=ip_window,
        )

    app.dependency_overrides[get_settings] = s


BAD = {"Authorization": "Bearer " + "y" * 43}


def admin_locked(r: httpx.Response, window: int) -> int:
    assert r.status_code == 429, r.text
    assert_matches(r.json(), "Error")
    assert r.json() == {"code": "rate_limited", "message": admin_kb.ADMIN_LIMITED_MESSAGE}
    assert r.headers["cache-control"] == "no-store"
    ra = int(r.headers["retry-after"])
    assert 1 <= ra <= window
    return ra


class FakeTime:
    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


async def test_r2_admin_threshold_exact_valid_token_does_not_reset(
    aenv: AEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Порог 3: две неудачи — 401; верный токен — 200 и счётчик не сбрасывает; третья неудача
    ещё 401 (порог — «после N»), дальше — 429 и для верного токена, и без заголовка; `Retry-After`
    — секунды до конца окна адреса (фиксированное окно 900 с)."""
    fake = FakeTime(900 * 2000 + 100.0)  # 100 с от начала окна
    monkeypatch.setattr(core_limits, "time", fake)
    admin_limits(aenv, per_ip=3)
    c = aenv.client
    assert [(await c.get(DOCS, headers=BAD)).status_code for _ in range(2)] == [401, 401]
    assert (await c.get(DOCS, headers=aenv.admin)).status_code == 200
    assert (await c.get(DOCS, headers=BAD)).status_code == 401  # третья
    assert admin_locked(await c.get(DOCS, headers=aenv.admin), 900) == 800
    admin_locked(await c.get(DOCS), 900)
    admin_locked(await c.get(DOCS, headers=BAD), 900)
    # 429 неудачами не считаются: на сброс не влияют (окно то же).
    fake.now += 799
    admin_locked(await c.get(DOCS, headers=aenv.admin), 900)
    fake.now += 1  # новое окно — сброс
    assert (await c.get(DOCS, headers=aenv.admin)).status_code == 200
    assert (await c.get(DOCS, headers=BAD)).status_code == 401


async def test_r2_admin_lock_with_real_redis(
    aenv: AEnv, redis_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Как в продуктиве (`main.lifespan`): счётчик неудач — в Redis; блокировка и 429 с верным
    токеном; в ключах и журнале — ни токена, ни адреса клиента."""
    from redis.asyncio import Redis

    caplog.set_level(logging.DEBUG)
    client = Redis.from_url(redis_url)
    app.state.admin_guard = admin_kb.AdminGuard(RedisFailureWindow(client))
    try:
        admin_limits(aenv, per_ip=2)
        c = aenv.client
        assert [(await c.get(DOCS, headers=BAD)).status_code for _ in range(2)] == [401, 401]
        admin_locked(await c.get(DOCS, headers=aenv.admin), 900)
        keys = " ".join(k.decode() for k in await client.keys("*"))
        assert keys.count(RedisFailureWindow.PREFIX) == 2, keys  # адрес и «всего»
        for secret in (aenv.token, "y" * 43, "127.0.0.1"):
            assert secret not in keys and secret not in caplog.text
    finally:
        await client.flushdb()
        await client.aclose()


async def test_r2_admin_redis_down_fails_open_fast(
    aenv: AEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis недоступен: вход работает (верный — 200, неверный — 401, 429 нет), быстро; в журнале
    — ошибка хранилища без адреса."""
    from redis.asyncio import Redis

    client = Redis.from_url(f"redis://127.0.0.1:{_closed_port()}/0", socket_connect_timeout=0.3)
    app.state.admin_guard = admin_kb.AdminGuard(RedisFailureWindow(client))
    try:
        admin_limits(aenv, per_ip=1)
        c = aenv.client
        started = time.monotonic()
        assert [(await c.get(DOCS, headers=BAD)).status_code for _ in range(3)] == [401] * 3
        assert (await c.get(DOCS, headers=aenv.admin)).status_code == 200
        assert time.monotonic() - started < 8
        assert "admin auth: failure store unavailable" in caplog.text
        own = [r.getMessage() for r in caplog.records if r.name == admin_kb.__name__]
        assert own and all("127.0.0.1" not in m and aenv.token not in m for m in own)
    finally:
        await client.aclose()

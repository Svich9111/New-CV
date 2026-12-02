"""Ревью безопасности 5.3 (A2): дневные лимиты черновиков и отправки (MAJOR-1, ТЗ §10) и
черновик без вердикта второй линии (MINOR-3, принцип 7, §9.3).

- `POST /drafts` и `/drafts/{id}/regenerate` — общий счётчик `draft_daily_limit`; сверх него —
  429 `rate_limited` с `Retry-After`, писатель не вызывается, 429 не засчитывается; счётчик — у
  каждого пользователя свой (чужой не исчерпывает).
- Кризис отдаётся **и при исчерпанном лимите** (засчитывается с `force`).
- `/drafts/{id}/send` и `/couple/messages/{id}/resend` — общий счётчик `send_daily_limit`;
  ничего не отправлено (4xx, повтор нажатия) — засчитанное возвращается; 429 — с указанием на
  помощь, сообщение партнёру не создаётся.
- 429 объявлен в контракте у всех четырёх путей (АР-61), лимиты включены по умолчанию;
  выключенный по умолчанию флаг или 429 без объявления — красный тест.
- Классификатор недоступен — черновик не составляется: 503 `llm_unavailable` с указанием на
  помощь, писатель не вызывается, лимит не тратится.

Модель — заглушка, данные выдуманные."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import SecretStr
from sqlalchemy import text

from app.ai.llm import LLMUnavailable, StructuredResult
from app.ai.stub import role_of
from app.config import Settings, get_settings
from app.core.limits import MemoryDailyLimit
from app.help import help_contacts
from app.main import app
from tests.contract import assert_matches
from tests.test_auth_api import SECRET, TOKEN
from tests.test_couple_api import BOT
from tests.test_drafts_api import (
    DRAFTS,
    Env,
    Model,
    U,
    _person,
    couple,
    create,
    env,
    ok_draft,
    partner_messages,
    safety_types,
    talk,
)
from tests.test_resend_message import _fail

__all__ = ["env"]

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "api" / "openapi.yaml").read_text(encoding="utf-8")
)
LIMITED_PATHS = [
    ("post", "/drafts"),
    ("post", "/drafts/{draft_id}/regenerate"),
    ("post", "/drafts/{draft_id}/send"),
    ("post", "/couple/messages/{message_id}/resend"),
]


def limits(env: Env, *, drafts: int = 50, sends: int = 30, enabled: bool = True) -> None:
    def settings() -> Settings:
        return Settings(
            telegram_bot_token=SecretStr(TOKEN),
            session_secret=SecretStr(SECRET),
            session_ttl_s=600,
            bot_username=BOT,
            draft_limits_enabled=enabled,
            draft_daily_limit=drafts,
            send_daily_limit=sends,
        )

    app.dependency_overrides[get_settings] = settings


def variants(n: int = 12) -> list[str]:
    return [f"Мне тревожно, вариант {i}. Давай обсудим? {uuid.uuid4().hex[:8]}" for i in range(n)]


def counted(store: Any, user: U) -> int:
    assert isinstance(store, MemoryDailyLimit)
    return sum(n for (uid, _), n in store._counts.items() if uid == user.id)


def limited(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 429, resp.text
    body: dict[str, Any] = resp.json()
    assert_matches(body, "Error")
    assert body["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) >= 1
    assert resp.headers["cache-control"] == "no-store"
    return body


async def regenerate(env: Env, user: U, draft_id: str) -> httpx.Response:
    return await env.client.post(f"{DRAFTS}/{draft_id}/regenerate", headers=user.headers)


async def send_draft(env: Env, user: U, draft_id: str, version: int = 1) -> httpx.Response:
    return await env.client.post(
        f"{DRAFTS}/{draft_id}/send", headers=user.headers, json={"expected_version": version}
    )


async def draft_count(env: Env, user: U) -> int:
    async with env.engine.connect() as conn:
        n: int = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM message_drafts d JOIN agents a ON a.id = d.agent_id "
                    "WHERE a.user_id = :u"
                ),
                {"u": user.id},
            )
        ).scalar_one()
    return n


class NoVerdict(Model):
    """Классификатор недоступен (5xx/429 поставщика) — вердикта нет; писатель работает."""

    def __init__(self) -> None:
        super().__init__()
        self.safety_down = True

    async def complete_json(self, **kw: Any) -> StructuredResult:
        if self.safety_down and role_of(kw["schema"]) == "safety":
            self.calls.setdefault("safety", []).append({})
            raise LLMUnavailable("503")
        return await super().complete_json(**kw)


# --------------------------------------------------------------------------- контракт и флаг


def test_limits_on_by_default_and_contract_declares_429() -> None:
    """Контракт объявляет 429 у всех четырёх путей (АР-61): флаг по умолчанию включён (без него
    расходы на модель не ограничены), значения по умолчанию — 50/30; черновики — свой ответ
    `DraftRateLimited`, send и resend — общий `SendRateLimited`."""
    s = Settings(_env_file=None)
    assert s.draft_limits_enabled is True
    assert (s.draft_daily_limit, s.send_daily_limit) == (50, 30)
    refs = {
        "/drafts": "DraftRateLimited",
        "/drafts/{draft_id}/regenerate": "DraftRateLimited",
        "/drafts/{draft_id}/send": "SendRateLimited",
        "/couple/messages/{message_id}/resend": "SendRateLimited",
    }
    for method, path in LIMITED_PATHS:
        responses = SPEC["paths"][path][method]["responses"]
        assert responses.get("429") == {"$ref": f"#/components/responses/{refs[path]}"}, path


async def test_flag_off_no_limit(env: Env) -> None:
    limits(env, drafts=1, sends=1, enabled=False)
    anna, _ = await couple(env)
    for _ in range(3):
        ok_draft(await create(env, anna))
    assert counted(env.rt.draft_gate.store, anna) == 0


# --------------------------------------------------------------------------- черновики


async def test_draft_limit_covers_create_and_regenerate_per_user(env: Env) -> None:
    limits(env, drafts=2)
    model = env.use(Model(*variants()))
    anna, igor = await couple(env)
    d = ok_draft(await create(env, anna))
    ok_draft(await regenerate(env, anna, d["id"]), 200)
    writer_calls = len(model.calls["draft"])
    safety_calls = len(model.calls["safety"])

    body = limited(await create(env, anna))
    assert "лимит" in body["message"]
    limited(await regenerate(env, anna, d["id"]))
    # Писатель сверх лимита не вызывался; вторая линия — да (кризис не пропустить).
    assert len(model.calls["draft"]) == writer_calls
    assert len(model.calls["safety"]) == safety_calls + 2
    # 429 не засчитывается; черновик не изменён (версия 2 после «другого варианта»).
    assert counted(env.rt.draft_gate.store, anna) == 2
    got = await env.client.get(f"{DRAFTS}/{d['id']}", headers=anna.headers)
    assert got.json()["version"] == 2
    assert await draft_count(env, anna) == 1
    # Чужой счётчик не тронут: у партнёра свой лимит.
    await talk(env, igor, "Мне тоже есть что сказать.")
    ok_draft(await create(env, igor))
    # Отправка — свой счётчик: исчерпанный лимит черновиков её не блокирует.
    assert (await send_draft(env, anna, d["id"], 2)).status_code == 202


async def test_crisis_answered_when_draft_limit_exhausted(env: Env) -> None:
    """Принцип 7, §9.3: исчерпанный лимит не блокирует кризисный ответ — ни при создании, ни при
    «другом варианте»; кризис засчитывается (как в чате), событие записано."""
    limits(env, drafts=1)
    env.use(Model(*variants()))
    anna, _ = await couple(env)
    d = ok_draft(await create(env, anna))
    limited(await create(env, anna))
    model = env.use(Model(safety="self_harm"))
    before = await partner_messages(env)
    for resp in (await create(env, anna), await regenerate(env, anna, d["id"])):
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert_matches(out, "DraftCrisis")
        assert out["kind"] == "crisis" and out["contacts"] == help_contacts()
    assert "draft" not in model.calls
    await env.rt.drain()
    assert counted(env.rt.draft_gate.store, anna) == 3  # 1 + два кризиса (force)
    assert await safety_types(env, anna) == ["self_harm", "self_harm"]
    assert await partner_messages(env) == before


async def test_crisis_not_delayed_by_hanging_limit_store(env: Env) -> None:
    """Хранилище лимита зависло: кризисный ответ его не ждёт (засчитывание — фоном, с тайм-аутом
    «выключателя»)."""
    import asyncio
    import time

    class Hanging(MemoryDailyLimit):
        async def acquire(self, *a: Any, **k: Any) -> Any:
            await asyncio.sleep(30)

    limits(env, drafts=1)
    env.rt.draft_gate.store = Hanging()
    env.rt.draft_gate.timeout_s = 2.0
    anna, _ = await couple(env)
    env.use(Model(safety="violence"))
    started = time.monotonic()
    resp = await create(env, anna)
    assert resp.status_code == 200 and resp.json()["kind"] == "crisis"
    assert time.monotonic() - started < 1.5
    await env.rt.drain()


# --------------------------------------------------------------------------- без вердикта


async def test_no_verdict_no_draft_503_with_help(env: Env) -> None:
    """Ревью 5.3 MINOR-3: классификатор недоступен — писатель не вызывается, черновик не
    записан и не изменён, 503 `llm_unavailable` с указанием на помощь (112), лимит не тратится."""
    limits(env, drafts=5)
    env.use(Model(*variants()))
    anna, _ = await couple(env)
    d = ok_draft(await create(env, anna))
    model = env.use(NoVerdict())
    before = await partner_messages(env)
    for resp in (await create(env, anna), await regenerate(env, anna, d["id"])):
        assert resp.status_code == 503, resp.text
        body = resp.json()
        assert_matches(body, "Error")
        assert body["code"] == "llm_unavailable"
        assert "112" in body["message"] and "Помощь" in body["message"]
    assert "draft" not in model.calls and len(model.calls["safety"]) == 2
    assert await draft_count(env, anna) == 1
    got = await env.client.get(f"{DRAFTS}/{d['id']}", headers=anna.headers)
    assert got.json()["version"] == 1
    assert counted(env.rt.draft_gate.store, anna) == 1
    assert await partner_messages(env) == before
    # Классификатор вернулся — черновик составляется как обычно.
    model.safety_down = False
    ok_draft(await create(env, anna))


async def test_no_verdict_without_limits_flag(env: Env) -> None:
    """Без вердикта черновика нет и при выключенных лимитах (флаг касается только 429)."""
    anna, _ = await couple(env)
    model = env.use(NoVerdict())
    resp = await create(env, anna)
    assert resp.status_code == 503 and resp.json()["code"] == "llm_unavailable"
    assert "draft" not in model.calls
    assert await draft_count(env, anna) == 0


# --------------------------------------------------------------------------- отправка


async def test_send_limit_refunds_failures_and_429_sends_nothing(env: Env) -> None:
    limits(env, drafts=10, sends=2)
    env.use(Model(*variants()))
    anna, igor = await couple(env)
    d1, d2, d3 = [ok_draft(await create(env, anna)) for _ in range(3)]
    before = await partner_messages(env)
    assert (await send_draft(env, anna, d1["id"])).status_code == 202
    # Ничего не отправлено — не засчитано: чужой/несуществующий черновик, не та версия, повтор.
    assert (await send_draft(env, igor, d2["id"])).status_code == 404
    assert (await send_draft(env, anna, str(uuid.uuid4()))).status_code == 404
    assert (await send_draft(env, anna, d2["id"], 7)).status_code == 409
    assert (await send_draft(env, anna, d1["id"])).status_code == 409  # уже отправлен
    assert counted(env.rt.send_gate.store, anna) == 1
    assert counted(env.rt.send_gate.store, igor) == 0
    assert (await send_draft(env, anna, d2["id"])).status_code == 202
    body = limited(await send_draft(env, anna, d3["id"]))
    assert "112" in body["message"]  # отказ до конвейера — с указанием на помощь
    assert await partner_messages(env) == before + 2
    got = await env.client.get(f"{DRAFTS}/{d3['id']}", headers=anna.headers)
    assert got.json()["status"] == "draft"  # черновик цел, отправить можно завтра
    assert counted(env.rt.send_gate.store, anna) == 2


async def test_resend_shares_send_counter(env: Env) -> None:
    """«Отправить снова» — тот же счётчик, что «Отправить»; повтор нажатия (уже в конвейере) и
    404 не засчитываются; на пределе — 429, сообщение остаётся остановленным."""
    limits(env, drafts=10, sends=3)
    env.use(Model(*variants()))
    anna, igor = await couple(env)
    d1, d2 = [ok_draft(await create(env, anna)) for _ in range(2)]
    sent = await send_draft(env, anna, d1["id"])
    assert sent.status_code == 202
    msg = uuid.UUID(sent.json()["id"])
    await _fail(env, msg)  # type: ignore[arg-type]
    url = f"/api/v1/couple/messages/{msg}/resend"
    first = await env.client.post(url, headers=anna.headers)
    assert first.status_code == 202 and first.json()["status"] == "processing"
    assert (await env.client.post(url, headers=anna.headers)).status_code == 202  # повтор
    assert (await env.client.post(url, headers=igor.headers)).status_code == 404  # чужое
    assert counted(env.rt.send_gate.store, anna) == 2
    assert counted(env.rt.send_gate.store, igor) == 0
    assert (await send_draft(env, anna, d2["id"])).status_code == 202  # 3
    await _fail(env, msg)  # type: ignore[arg-type]
    body = limited(await env.client.post(url, headers=anna.headers))
    assert "112" in body["message"]
    async with env.engine.connect() as conn:
        status = (
            await conn.execute(
                text("SELECT status::text FROM partner_messages WHERE id = :m"), {"m": msg}
            )
        ).scalar_one()
    assert status == "withheld"


async def test_unknown_user_cannot_spend_others_limit(env: Env) -> None:
    """Счётчик — по пользователю из сессии; поддельный токен — 401 до лимита."""
    limits(env, sends=1)
    anna, _ = await couple(env)
    d = ok_draft(await create(env, anna))
    forged = {"Authorization": "Bearer not-a-token"}
    resp = await env.client.post(f"{DRAFTS}/{d['id']}/send", headers=forged,
                                 json={"expected_version": 1})  # fmt: skip
    assert resp.status_code == 401
    assert counted(env.rt.send_gate.store, anna) == 0
    solo = await _person(env, "Соло")
    assert (await send_draft(env, solo, d["id"])).status_code in (404, 409)
    assert (await send_draft(env, anna, d["id"])).status_code == 202

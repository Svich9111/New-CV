"""Б-92 (A1, миграция 0022): ``memory_release(token, count_attempt)`` — снятие аренды памяти без
расхода попытки при паузе воркера на отклонённом ключе модели (DECISIONS АР-49 п.5, АР-56
дополнение; ТЗ §10).

- функция: по своему токену любой фазы снимает аренду (агент сразу свободен), ``false`` —
  попытка возвращена (не ниже 0), ``true`` — счётчик как есть; чужой, устаревший, NULL токен,
  удалённый аккаунт — ``false`` без изменений; ``count_attempt`` NULL — 22023; отметки
  извлечения и сжатия не трогает; EXECUTE — только ``feelings_worker``, SECURITY DEFINER,
  ``search_path = public, pg_temp``;
- воркер: задача с отклонённым ключом и не начатые задачи пачки (пауза и остановка) —
  ``memory_release(…, false)``; сбой снятия проход не роняет; ошибка не настройки (сеть) —
  аренда не снимается.

Аренды ставит суперпользователь прямо в строке агента (общая тестовая БД: захват выдал бы чужих
агентов). Данные выдуманные."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ai import memory as ai_memory
from app.db import make_sessionmaker, sqlstate
from app.repositories import memory_work as mw
from app.workers.health import Heartbeat
from app.workers.memory import MemoryWorker, WorkerSettings
from tests.test_couple_functions import SM
from tests.test_memory_worker import FP, KEYS, Model, person

FUNC = "memory_release(uuid, boolean)"


async def _lease(engine: AsyncEngine, agent: uuid.UUID, kind: str = "extract", attempts: int = 3):
    token = uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE agents SET memory_lease_token = :t, memory_lease_kind = :k, "
                "memory_lease_at = now(), memory_lease_until = now() + interval '10 minutes', "
                "memory_attempts = :n, memory_partner_through_at = now() - interval '1 hour', "
                "memory_partner_through_id = :t WHERE id = :a"
            ),
            {"t": token, "k": kind, "n": attempts, "a": agent},
        )
    return token


async def _state(engine: AsyncEngine, agent: uuid.UUID) -> Any:
    async with engine.connect() as c:
        return (
            await c.execute(
                text(
                    "SELECT memory_lease_token AS token, memory_lease_kind AS kind, "
                    "memory_attempts AS n, memory_partner_through_id AS mark, "
                    "memory_compacted_at AS compacted, "
                    "(memory_lease_token IS NULL OR memory_lease_until < now()) AS free "
                    "FROM agents WHERE id = :a"
                ),
                {"a": agent},
            )
        ).one()


async def _release(engine: AsyncEngine, token: Any, count: Any) -> Any:
    async with engine.connect() as c, c.begin():
        await c.execute(text("SET LOCAL ROLE feelings_worker"))
        return (
            await c.execute(text("SELECT memory_release(:t, :c)"), {"t": token, "c": count})
        ).scalar_one()


@pytest.mark.parametrize("kind", ["extract", "compact"])
async def test_release_without_attempt_frees_agent_and_keeps_marks(
    engine: AsyncEngine, sessionmaker: SM, kind: str
) -> None:
    """Своя аренда любой фазы: токен и вид сняты, агент сразу свободен, попытка возвращена;
    отметки извлечения/сжатия не тронуты; повтор тем же токеном — ``false``."""
    who = await person(engine, sessionmaker, "Вера")
    token = await _lease(engine, who.agent_id, kind, attempts=3)
    before = await _state(engine, who.agent_id)
    assert await _release(engine, token, False) is True
    after = await _state(engine, who.agent_id)
    assert (after.token, after.kind, after.n, after.free) == (None, None, 2, True)
    assert (after.mark, after.compacted) == (before.mark, before.compacted)
    assert await _release(engine, token, False) is False
    assert (await _state(engine, who.agent_id)).n == 2  # повтор ничего не меняет


async def test_release_counting_attempt_and_floor_zero(
    engine: AsyncEngine, sessionmaker: SM
) -> None:
    """``count_attempt = true`` — счётчик как есть; ``false`` при 0 — не ниже 0 (CHECK)."""
    who = await person(engine, sessionmaker, "Ира")
    token = await _lease(engine, who.agent_id, attempts=4)
    assert await _release(engine, token, True) is True
    assert (await _state(engine, who.agent_id)).n == 4
    token = await _lease(engine, who.agent_id, attempts=0)
    assert await _release(engine, token, False) is True
    assert (await _state(engine, who.agent_id)).n == 0


async def test_foreign_null_and_stale_tokens_change_nothing(
    engine: AsyncEngine, sessionmaker: SM
) -> None:
    """Чужой (случайный) токен, NULL, токен перехваченной аренды — ``false``; аренда цела."""
    who = await person(engine, sessionmaker, "Ада")
    old = await _lease(engine, who.agent_id, attempts=2)
    current = await _lease(engine, who.agent_id, attempts=2)  # «перехвачена» другой копией
    for token in (uuid.uuid4(), None, old):
        assert await _release(engine, token, False) is False, token
    state = await _state(engine, who.agent_id)
    assert (state.token, state.n) == (current, 2)


async def test_count_attempt_null_is_22023(engine: AsyncEngine, sessionmaker: SM) -> None:
    who = await person(engine, sessionmaker, "Зоя")
    token = await _lease(engine, who.agent_id)
    with pytest.raises(DBAPIError) as err:
        await _release(engine, token, None)
    assert sqlstate(err.value) == "22023"
    assert (await _state(engine, who.agent_id)).token == token


async def test_deleted_account_is_false(engine: AsyncEngine, sessionmaker: SM) -> None:
    """Аккаунт удалён (агент каскадом) — ``false``, без ошибки (Б-44)."""
    who = await person(engine, sessionmaker, "Лея")
    token = await _lease(engine, who.agent_id)
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM users WHERE id = :u"), {"u": who.user_id})
    assert await _release(engine, token, False) is False


async def test_privileges_and_properties(engine: AsyncEngine) -> None:
    """EXECUTE — только ``feelings_worker`` (ни ``PUBLIC``, ни приложения, ни ролей входа);
    SECURITY DEFINER, ``search_path = public, pg_temp``; результат — boolean, без текстов."""
    async with engine.connect() as c:
        row = (
            await c.execute(
                text(
                    "SELECT p.prosecdef, p.proconfig, pg_get_function_result(p.oid) AS res "
                    "FROM pg_proc p WHERE p.oid = to_regprocedure(:f)"
                ),
                {"f": FUNC},
            )
        ).one()
        assert row.prosecdef is True and "search_path=public, pg_temp" in row.proconfig
        assert row.res == "boolean"
        for role in ("public", "feelings_app", "feelings_api", "feelings_admin",
                     "feelings_billing", "feelings_worker"):  # fmt: skip
            ok = (
                await c.execute(
                    text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"), {"r": role, "f": FUNC}
                )
            ).scalar_one()
            assert ok is (role == "feelings_worker"), role


async def test_app_role_cannot_release(engine: AsyncEngine, sessionmaker: SM) -> None:
    """Под ``feelings_app`` — 42501: снять чужую (и свою) аренду приложение не может."""
    who = await person(engine, sessionmaker, "Ника")
    token = await _lease(engine, who.agent_id)
    async with engine.connect() as c, c.begin():
        await c.execute(text("SET LOCAL ROLE feelings_app"))
        with pytest.raises(DBAPIError) as err:
            await c.execute(text("SELECT memory_release(:t, false)"), {"t": token})
    assert sqlstate(err.value) == "42501"
    assert (await _state(engine, who.agent_id)).token == token


async def test_release_vs_completion_race_one_wins(engine: AsyncEngine, sessionmaker: SM) -> None:
    """Гонка снятия и завершения сжатия той же аренды: ровно одно проходит (строка агента —
    одна блокировка), взаимоблокировки нет."""
    who = await person(engine, sessionmaker, "Майя")
    token = await _lease(engine, who.agent_id, kind="compact", attempts=1)

    async def done() -> bool:
        async with sessionmaker() as s, s.begin():
            await s.execute(text("SET LOCAL ROLE feelings_app"))
            await s.execute(
                text("SELECT set_config('app.user_id', :u, true)"), {"u": str(who.user_id)}
            )
            return bool(
                (
                    await s.execute(text("SELECT app_memory_compaction_done(:t)"), {"t": token})
                ).scalar_one()
            )

    results = await asyncio.gather(_release(engine, token, False), done())
    assert sorted(results) == [False, True], results
    assert (await _state(engine, who.agent_id)).token is None


# --------------------------------------------------------------------------- воркер


class _Claim:
    def __init__(self) -> None:
        self.token = uuid.uuid4()


def _worker(released: list[tuple[uuid.UUID, bool]], monkeypatch: pytest.MonkeyPatch) -> Any:
    async def release(sm: Any, token: uuid.UUID, *, count_attempt: bool) -> bool:
        released.append((token, count_attempt))
        return True

    monkeypatch.setattr(mw, "release", release)
    return MemoryWorker(
        worker_sm=None,  # type: ignore[arg-type]
        app_sm=None,  # type: ignore[arg-type]
        keys=KEYS,
        fingerprints=FP,
        models=None,  # type: ignore[arg-type]
        settings=WorkerSettings(),
        heartbeat=Heartbeat(None),
    )


def _outcome(status: str, error: str | None = None) -> ai_memory.Outcome:
    return ai_memory.Outcome("extract", status, error=error)  # type: ignore[arg-type]


async def test_worker_pause_releases_failed_and_unstarted_without_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ключ отклонён на первой задаче пачки из трёх: аренда её и двух не начатых снимается
    ``count_attempt=false``; сжатие не захватывается (пауза)."""
    claims = [_Claim(), _Claim(), _Claim()]
    released: list[tuple[uuid.UUID, bool]] = []
    w = _worker(released, monkeypatch)

    async def claim_x(*a: Any, **k: Any) -> list[Any]:
        return claims

    async def claim_c(*a: Any, **k: Any) -> list[Any]:
        raise AssertionError("на паузе сжатие не захватывается")

    async def extract(*a: Any, **k: Any) -> Any:
        return _outcome("error", "auth")

    monkeypatch.setattr(mw, "claim_extraction", claim_x)
    monkeypatch.setattr(mw, "claim_compaction", claim_c)
    monkeypatch.setattr(ai_memory, "run_extraction", extract)
    out = await w.run_once()
    assert [o.error for o in out] == ["auth"]
    assert released == [(c.token, False) for c in claims]


async def test_worker_network_error_keeps_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка не настройки (модель недоступна) — не пауза: аренда не снимается (истечёт, попытка
    засчитана), следующие задачи пачки идут."""
    claims = [_Claim(), _Claim()]
    released: list[tuple[uuid.UUID, bool]] = []
    w = _worker(released, monkeypatch)

    async def claim_x(*a: Any, **k: Any) -> list[Any]:
        return claims

    async def claim_c(*a: Any, **k: Any) -> list[Any]:
        return []

    async def extract(*a: Any, **k: Any) -> Any:
        return _outcome("error", "unavailable")

    monkeypatch.setattr(mw, "claim_extraction", claim_x)
    monkeypatch.setattr(mw, "claim_compaction", claim_c)
    monkeypatch.setattr(ai_memory, "run_extraction", extract)
    out = await w.run_once()
    assert [o.error for o in out] == ["unavailable", "unavailable"]
    assert released == []


async def test_worker_stop_releases_unstarted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Остановка посреди пачки: начатая задача дорабатывается, аренда не начатых снимается без
    расхода попытки (их сразу возьмёт следующий процесс)."""
    claims = [_Claim(), _Claim(), _Claim()]
    released: list[tuple[uuid.UUID, bool]] = []
    w = _worker(released, monkeypatch)
    stop = asyncio.Event()

    async def claim_x(*a: Any, **k: Any) -> list[Any]:
        return claims

    async def extract(*a: Any, **k: Any) -> Any:
        stop.set()
        return _outcome("done")

    monkeypatch.setattr(mw, "claim_extraction", claim_x)
    monkeypatch.setattr(ai_memory, "run_extraction", extract)
    out = await w.run_once(stop)
    assert [o.status for o in out] == ["done"]
    assert released == [(c.token, False) for c in claims[1:]]


async def test_worker_release_failure_does_not_break_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Сбой снятия (БД недоступна) — проход не падает, в журнале только вид ошибки."""
    w = _worker([], monkeypatch)

    async def broken(*a: Any, **k: Any) -> bool:
        raise ConnectionError("нет БД")

    async def claim_x(*a: Any, **k: Any) -> list[Any]:
        return [_Claim(), _Claim()]

    async def extract(*a: Any, **k: Any) -> Any:
        return _outcome("error", "quota")

    monkeypatch.setattr(mw, "release", broken)
    monkeypatch.setattr(mw, "claim_extraction", claim_x)
    monkeypatch.setattr(ai_memory, "run_extraction", extract)
    out = await w.run_once()
    assert [o.error for o in out] == ["quota"]
    assert "lease release failed: ConnectionError" in caplog.text
    assert "нет БД" not in caplog.text


async def test_worker_real_db_release_returns_attempt(
    engine: AsyncEngine, sessionmaker: SM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Настоящая функция через слой доступа: пауза на ``auth`` возвращает попытку агента."""
    who = await person(engine, sessionmaker, "Ева")
    token = await _lease(engine, who.agent_id, attempts=1)

    class C:
        def __init__(self) -> None:
            self.token = token

    async def claim_x(*a: Any, **k: Any) -> list[Any]:
        return [C()]

    async def claim_c(*a: Any, **k: Any) -> list[Any]:
        return []

    async def extract(*a: Any, **k: Any) -> Any:
        return _outcome("error", "auth")

    monkeypatch.setattr(mw, "claim_extraction", claim_x)
    monkeypatch.setattr(mw, "claim_compaction", claim_c)
    monkeypatch.setattr(ai_memory, "run_extraction", extract)
    w = MemoryWorker(
        worker_sm=make_sessionmaker(engine), app_sm=sessionmaker, keys=KEYS, fingerprints=FP,
        models=Model(), settings=WorkerSettings(), heartbeat=Heartbeat(None),  # type: ignore[arg-type]
    )  # fmt: skip
    await w.run_once()
    state = await _state(engine, who.agent_id)
    assert (state.token, state.n, state.free) == (None, 0, True)

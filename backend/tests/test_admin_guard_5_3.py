"""Ревью безопасности 5.3 (A2): неудачные входы в админ-API (предложение A7, ADMIN.md §7;
MINOR-2) и проверка загружаемого файла вне цикла событий (MINOR-7).

- 401 засчитываются по адресу клиента и всего; на пороге — 429 `rate_limited` с `Retry-After`,
  **и с верным токеном** (иначе 429/200 — подсказка для подбора); 403 `admin_only` (сессия
  пользователя Mini App) неудачей не считается; другой адрес не затронут порогом адреса, но
  затронут общим порогом; в хранилище и журнале нет ни токена, ни адреса.
- Хранилище недоступно — вход работает (проверка пропускается, ошибка — в журнал).
- Флаг включён по умолчанию; 429 объявлен в контракте у всех путей `/admin/*` под входом
  администратора (АР-61).
- `detect_format` идёт в потоке: пока он работает, цикл событий обслуживает другие задачи.

Данные выдуманные."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.routing import APIRoute

from app.api import admin_kb
from app.config import Settings, get_settings
from app.core.limits import MemoryFailureWindow, RedisFailureWindow
from app.main import app
from tests.contract import assert_matches
from tests.test_admin_kb_api import DOCS, Env, book, env, form, upload
from tests.test_chat_api_a8 import redis_url

__all__ = ["env", "redis_url"]

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "api" / "openapi.yaml").read_text(encoding="utf-8")
)


def guarded(env: Env, *, per_ip: int = 3, total: int = 100, enabled: bool = True) -> None:
    base = app.dependency_overrides[get_settings]()

    def settings() -> Settings:
        return base.model_copy(
            update={
                "admin_auth_limit_enabled": enabled,
                "admin_auth_fail_per_ip": per_ip,
                "admin_auth_fail_total": total,
            }
        )

    app.dependency_overrides[get_settings] = settings


@pytest.fixture
async def guard(env: Env) -> AsyncIterator[admin_kb.AdminGuard]:
    prev = app.state.admin_guard
    app.state.admin_guard = g = admin_kb.AdminGuard(MemoryFailureWindow())
    yield g
    app.state.admin_guard = prev


def _client(env: Env, host: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 40000)), base_url="http://test"
    )


def locked(resp: httpx.Response) -> None:
    assert resp.status_code == 429, resp.text
    assert_matches(resp.json(), "Error")
    assert resp.json()["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) >= 1
    assert resp.headers["cache-control"] == "no-store"


def bad() -> dict[str, str]:
    return {"Authorization": "Bearer " + "x" * 43}


def test_admin_limit_on_by_default_and_contract_declares_429() -> None:
    """Флаг по умолчанию включён (АР-61), и каждый путь `/admin/*`, который сервер отдаёт под
    входом администратора (`admin_access`), объявляет 429 `AdminRateLimited` в контракте —
    новый админ-путь без 429 в контракте сделает тест красным."""
    s = Settings(_env_file=None)
    assert s.admin_auth_limit_enabled is True
    assert (s.admin_auth_fail_per_ip, s.admin_auth_fail_ip_window_s) == (10, 900)
    assert (s.admin_auth_fail_total, s.admin_auth_fail_total_window_s) == (100, 3600)
    # Маршруты админ-API (app.main подключает admin_kb.router с префиксом /api/v1; обход
    # include_router — tests/test_contract.py::_served_routes подтверждает, что они отдаются).
    served = [
        (method.lower(), route)
        for route in admin_kb.router.routes
        if isinstance(route, APIRoute)
        for method in (route.methods or set()) - {"HEAD", "OPTIONS"}
    ]
    assert len(served) >= 3, served
    for method, route in served:
        assert route.path.startswith("/admin/"), route.path
        assert admin_kb.admin_access in _dependency_calls(route.dependant), route.path
        declared = SPEC["paths"][route.path][method]["responses"].get("429")
        assert declared == {"$ref": "#/components/responses/AdminRateLimited"}, route.path


def _dependency_calls(dependant: Any) -> set[Any]:
    calls = {dependant.call}
    for sub in dependant.dependencies:
        calls |= _dependency_calls(sub)
    return calls


async def test_flag_off_never_429(env: Env, guard: admin_kb.AdminGuard) -> None:
    guarded(env, per_ip=1, enabled=False)
    for _ in range(4):
        assert (await env.client.get(DOCS, headers=bad())).status_code == 401
    assert (await env.client.get(DOCS, headers=env.admin)).status_code == 200


async def test_per_address_lock_even_with_valid_token(
    env: Env, guard: admin_kb.AdminGuard, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    guarded(env, per_ip=3)
    async with _client(env, "203.0.113.7") as attacker, _client(env, "198.51.100.9") as admin:
        assert (await attacker.get(DOCS, headers=env.admin)).status_code == 200  # не неудача
        for headers in (bad(), {}, {"Authorization": "Basic Zm9vOmJhcg=="}):
            assert (await attacker.get(DOCS, headers=headers)).status_code == 401
        locked(await attacker.get(DOCS, headers=bad()))
        locked(await attacker.get(DOCS, headers=env.admin))  # и с верным токеном
        locked(await attacker.post(DOCS, headers=env.admin, files={"file": ("a.txt", book())},
                                   data=form()))  # fmt: skip
        locked(await attacker.delete(f"{DOCS}/00000000-0000-0000-0000-000000000000",
                                     headers=env.admin))  # fmt: skip
        # Другой адрес не затронут.
        assert (await admin.get(DOCS, headers=env.admin)).status_code == 200
    # Ни токена, ни адреса — ни в ключах счётчика, ни в журнале.
    store = guard.store
    assert isinstance(store, MemoryFailureWindow)
    keys = " ".join(k for k, _, _ in store._counts)
    for secret in (env.token, "203.0.113.7", "198.51.100.9", "x" * 43):
        assert secret not in keys
        assert secret not in caplog.text
    assert "event=locked scope=ip" in caplog.text


async def test_user_session_403_is_not_a_failure(env: Env, guard: admin_kb.AdminGuard) -> None:
    from tests.test_auth_api import _init_data, _tg

    guarded(env, per_ip=2)
    resp = await env.client.post("/api/v1/auth/telegram", json={"init_data": _init_data(_tg())})
    user = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    for _ in range(4):
        assert (await env.client.get(DOCS, headers=user)).status_code == 403
    assert (await env.client.get(DOCS, headers=env.admin)).status_code == 200


async def test_total_lock_covers_all_addresses(env: Env, guard: admin_kb.AdminGuard) -> None:
    guarded(env, per_ip=100, total=4)
    for i in range(4):
        async with _client(env, f"192.0.2.{i + 1}") as c:
            assert (await c.get(DOCS, headers=bad())).status_code == 401
    async with _client(env, "192.0.2.200") as fresh:
        locked(await fresh.get(DOCS, headers=env.admin))


async def test_store_unavailable_fails_open(
    env: Env, guard: admin_kb.AdminGuard, caplog: pytest.LogCaptureFixture
) -> None:
    class Down:
        async def count(self, *a: Any, **k: Any) -> Any:
            raise ConnectionError("redis down")

        async def add(self, *a: Any, **k: Any) -> Any:
            raise ConnectionError("redis down")

    guarded(env, per_ip=1)
    guard.store = Down()
    assert (await env.client.get(DOCS, headers=bad())).status_code == 401
    assert (await env.client.get(DOCS, headers=bad())).status_code == 401
    assert (await env.client.get(DOCS, headers=env.admin)).status_code == 200
    assert "failure store unavailable (ConnectionError)" in caplog.text


async def test_redis_failure_window(redis_url: str) -> None:
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url)
    try:
        store = RedisFailureWindow(client)
        now = 1_000_000.0
        assert (await store.count("ip:abc", 900, now=now)).count == 0
        for n in (1, 2, 3):
            assert (await store.add("ip:abc", 900, now=now)).count == n
        state = await store.count("ip:abc", 900, now=now)
        assert state.count == 3 and 1 <= state.retry_after_s <= 900
        # Следующее окно — с нуля.
        assert (await store.count("ip:abc", 900, now=now + 900)).count == 0
        keys = [k.decode() for k in await client.keys("*")]
        assert keys and all(k.startswith("feelings:admin:fail:ip:abc:900:") for k in keys)
        assert 0 < await client.ttl(keys[0]) <= 900 + 60
    finally:
        await client.aclose()


# --------------------------------------------------------------------------- MINOR-7


async def test_detect_format_runs_off_event_loop(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Пока проверка файла идёт (здесь — искусственно 0,6 с), цикл событий отвечает: тикер
    успевает много раз, а сама проверка выполняется не в потоке цикла."""
    real = admin_kb.detect_format
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def slow(filename: str, data: bytes) -> str | None:
        seen.append(threading.get_ident())
        time.sleep(0.6)
        return real(filename, data)

    monkeypatch.setattr(admin_kb, "detect_format", slow)
    ticks = 0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    try:
        resp = await upload(env, book("thread"))
    finally:
        stop.set()
        await t
    assert resp.status_code == 202, resp.text
    assert seen and seen[0] != loop_thread
    assert ticks >= 20, ticks

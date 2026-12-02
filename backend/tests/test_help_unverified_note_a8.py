"""A8 — негативные проверки Б-110 (пометка «список служб помощи не проверен оператором»;
решение оператора к АР-60, DECISIONS.md; ТЗ §9.3, принцип 7; ФТ-17).

Дополняет ``test_help_unverified_note.py`` и ``test_help_unverified_note_drafts.py`` (A1):

- отказ **старта** настоящего процесса (импорт ``app.main`` из копии ``app/`` с подменённым
  ``help_contacts.json``; продуктовый файл не трогается) при непроверенном списке без пометки,
  с пустой, из одних пробелов (в т.ч. юникодных), ``null``/не строкой, длиннее 300 символов —
  в режиме АР-60 (``staging`` + флаг) и в ``test``; текст пометки в сообщении об отказе не
  выводится;
- граница 300 символов Unicode (кодовые точки, как ``maxLength`` JSON Schema): 300 эмодзи вне
  BMP (600 единиц UTF-16) — старт и ``GET /help`` по HTTP отдаёт пометку байт в байт; журнал
  старта без текста пометки;
- проверенный список с любым содержимым ``unverified_note`` (текст, мусор, 301 символ) —
  клиенту ``null`` во всех местах выдачи;
- внутренняя ``note`` — ни в контракте, ни в одном ответе (``/help``, ``/help/contacts``,
  история чата, событие ``crisis`` живое и повтор АР-51, ``DraftCrisis``), ни в
  ``safety_events``/``audit_log``, ни в журнале;
- ``/help`` публичен (любой ``Authorization``, без онбординга), ``no-store``, только GET;
- повтор события ``crisis`` с ключом (АР-51) — тот же набор полей и те же значения;
- одиночный суррогат в пометке — дефект (строгий xfail A8-Б110-D1).

Все данные выдуманы."""

# ruff: noqa: S603

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app import help as help_mod
from app.config import ConfigError
from app.core.crypto import generate_key_entry
from app.help import (
    HELP_CONTACTS,
    HELP_CONTACTS_PATH,
    UNVERIFIED_NOTE_MAX,
    help_contacts,
    help_payload,
    help_status,
    parse_help_contacts,
)
from app.main import app
from tests.contract import SPEC, assert_matches
from tests.test_chat_idempotency import send
from tests.test_drafts_api import (  # noqa: F401 — фикстура `env`
    DRAFTS,
    Env,
    Model,
    couple,
    create,
    env,
    ok_draft,
)

BACKEND = Path(__file__).resolve().parents[1]
RAW = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
NOTE = RAW["unverified_note"]
INTERNAL_NOTE = RAW["note"]
CONTACT = [{"name": "Экстренные службы", "phone": "112", "description": "d"}]
FLAG = "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK"
KEYS = generate_key_entry("k1")
EMOJI = "\U0001f6df"  # вне BMP: 1 символ Unicode, 2 единицы UTF-16


def _file(**fields: Any) -> str:
    data: dict[str, Any] = {"contacts": CONTACT}
    data.update(fields)
    return json.dumps(data, ensure_ascii=False)


# ====================================================================== настоящий процесс


@pytest.fixture(scope="module")
def tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Копия ``backend/app`` — файл списка подменяется в копии, продуктовый не меняется."""
    dst = tmp_path_factory.mktemp("b110_backend")
    shutil.copytree(BACKEND / "app", dst / "app", ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def _env(tree: Path, feelings_env: str, ack: bool) -> dict[str, str]:
    out = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(tree),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "FEELINGS_ENV": feelings_env,
        "FEELINGS_TELEGRAM_BOT_TOKEN": "123456:a8-b110-not-a-token",
        "FEELINGS_SESSION_SECRET": "s" * 40,
        "FEELINGS_BOT_USERNAME": "A8_b110_bot",
        "FEELINGS_TELEGRAM_WEBHOOK_SECRET": "a8-b110-webhook-" + "w" * 20,
        "FEELINGS_WEBAPP_URL": "https://a8-b110.example.test/",
        "FEELINGS_ENCRYPTION_KEYS": KEYS,
        "FEELINGS_ENCRYPTION_KEY_ID": "k1",
        "FEELINGS_DATABASE_URL": "postgresql+asyncpg://feelings_api:x@127.0.0.1:1/none",
        "FEELINGS_REDIS_URL": "redis://127.0.0.1:1/0",
    }
    if ack:
        out[FLAG] = "true"
    return out


def _import_main(
    tree: Path, raw: str, feelings_env: str, ack: bool
) -> subprocess.CompletedProcess[str]:
    (tree / "app" / "help_contacts.json").write_text(raw, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-c", "import app.main"],
        env=_env(tree, feelings_env, ack),
        cwd=tree,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


LONG = "я" * (UNVERIFIED_NOTE_MAX + 1)
REFUSED: dict[str, str] = {
    "нет поля": _file(verified_by_operator=False),
    "нет признака и пометки": _file(),
    "пустая": _file(verified_by_operator=False, unverified_note=""),
    "301 символ": _file(verified_by_operator=False, unverified_note=LONG),
    "301 эмодзи вне BMP": _file(verified_by_operator=False, unverified_note=EMOJI * 301),
    "только пробелы": _file(verified_by_operator=False, unverified_note="   \t\n  "),
    "юникодные пробелы": _file(verified_by_operator=False, unverified_note=" 　 "),
    "null": _file(verified_by_operator=False, unverified_note=None),
    "число": _file(verified_by_operator=False, unverified_note=112),
    "список": _file(verified_by_operator=False, unverified_note=["Уточняется"]),
    "признак строкой true": _file(verified_by_operator="true"),
}


@pytest.mark.parametrize(("feelings_env", "ack"), [("staging", True), ("test", False)])
@pytest.mark.parametrize("case", list(REFUSED))
def test_start_refused_without_valid_user_note(
    tree: Path, case: str, feelings_env: str, ack: bool
) -> None:
    """Б-110: непроверенный список без годной пометки — ошибка настройки, процесс API не
    стартует (и в режиме АР-60, и в test). Сообщение об отказе — без текста пометки."""
    run = _import_main(tree, REFUSED[case], feelings_env, ack)
    out = run.stdout + run.stderr
    assert run.returncode != 0, out
    assert "ConfigError" in out and "unverified_note" in out, out
    assert LONG not in out and EMOJI not in out


@pytest.mark.parametrize(
    "note",
    [
        "я" * UNVERIFIED_NOTE_MAX,
        EMOJI * UNVERIFIED_NOTE_MAX,  # 300 символов Unicode = 600 единиц UTF-16
        "  " + "ж" * UNVERIFIED_NOTE_MAX + "  ",  # обрезка пробелов до проверки длины
    ],
    ids=["300-cyr", "300-astral", "300-padded"],
)
def test_start_allowed_at_300_unicode_chars(tree: Path, note: str) -> None:
    run = _import_main(
        tree, _file(verified_by_operator=False, unverified_note=note), "staging", True
    )
    assert run.returncode == 0, run.stdout + run.stderr


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_real_process_serves_note_over_http_without_logging_it(tree: Path) -> None:
    """Режим АР-60 (``staging`` + флаг), пометка из 300 символов вне BMP и с кириллицей:
    ``GET /help`` по HTTP — пометка байт в байт, ``no-store``, публично (с негодным
    токеном тоже); ``/help/contacts`` — без пометки; журнал старта — без её текста и без
    внутренней ``note``."""
    note = "Уточняется " + EMOJI * (UNVERIFIED_NOTE_MAX - len("Уточняется "))
    assert len(note) == UNVERIFIED_NOTE_MAX
    raw = _file(verified_by_operator=False, note=INTERNAL_NOTE, unverified_note=note)
    (tree / "app" / "help_contacts.json").write_text(raw, encoding="utf-8")
    port = _free_port()
    cmd = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
           "--port", str(port)]  # fmt: skip
    proc = subprocess.Popen(
        cmd, env=_env(tree, "staging", True), cwd=tree, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )  # fmt: skip
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    out: list[str] = []
    bodies: list[httpx.Response] = []
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            out.append(line)
            if "Application startup complete" in line:
                base = f"http://127.0.0.1:{port}/api/v1"
                bodies.append(httpx.get(f"{base}/help", timeout=10))
                bodies.append(
                    httpx.get(f"{base}/help", headers={"Authorization": "Bearer x"}, timeout=10)
                )
                bodies.append(httpx.get(f"{base}/help/contacts", timeout=10))
                break
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        while True:
            try:
                item = lines.get(timeout=2)
            except queue.Empty:
                break
            if item is None:
                break
            out.append(item)
    log = "".join(out)
    assert len(bodies) == 3, log
    for r in bodies[:2]:
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        body = r.json()
        assert_matches(body, "HelpContactList")
        assert body["verified_by_operator"] is False
        assert body["unverified_note"] == note
        assert INTERNAL_NOTE not in r.text and "note" not in {*body} - {"unverified_note"}
    old = bodies[2]
    assert old.status_code == 200 and isinstance(old.json(), list)
    assert "unverified_note" not in old.text and INTERNAL_NOTE not in old.text
    assert "Уточняется" not in log and EMOJI not in log and INTERNAL_NOTE not in log
    assert "NOT verified" in log  # предупреждение АР-60 при старте есть


# ====================================================================== разбор в процессе


@pytest.mark.parametrize(
    "junk",
    ["Этот текст не показывать", "", "   ", 112, None, ["x"], LONG, EMOJI * 301],
    ids=["text", "empty", "spaces", "number", "null", "list", "301", "301-astral"],
)
async def test_verified_list_never_gives_note(monkeypatch: pytest.MonkeyPatch, junk: Any) -> None:
    """Проверенный список: что бы ни лежало в ``unverified_note`` — клиенту ``null``
    (``help_status``, ``GET /help``); старт не ломается."""
    parsed = parse_help_contacts(_file(verified_by_operator=True, unverified_note=junk))
    assert parsed.unverified_note is None
    monkeypatch.setattr(help_mod, "HELP_CONTACTS", parsed)
    assert help_status() == {"verified_by_operator": True, "unverified_note": None}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/v1/help")
    assert resp.status_code == 200
    body = resp.json()
    assert_matches(body, "HelpContactList")
    assert body["unverified_note"] is None and body["verified_by_operator"] is True
    if isinstance(junk, str) and junk.strip():
        assert junk not in resp.text


def test_contract_has_no_internal_note_field() -> None:
    """Внутренняя пометка ``note`` в контракт не выведена: ни в одной схеме выдачи списка."""
    schemas = SPEC["components"]["schemas"]
    for name in ("HelpContact", "HelpContactList", "ChatStreamCrisis", "DraftCrisis"):
        assert "note" not in schemas[name].get("properties", {}), name
    assert INTERNAL_NOTE not in json.dumps(SPEC, ensure_ascii=False)


def test_payload_is_built_from_file_not_code() -> None:
    """Текст пометки — из файла: ``help_payload`` возвращает ровно поле файла, без ``note``."""
    assert help_payload() == {
        "contacts": help_contacts(),
        "verified_by_operator": False,
        "unverified_note": NOTE,
    }
    assert HELP_CONTACTS.unverified_note == NOTE


async def test_help_is_public_get_only_no_store() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for headers in (
            {},
            {"Authorization": "Bearer " + "x" * 400},
            {"Authorization": "Basic Zm9vOmJhcg=="},
            {"Authorization": ""},
            {"Cookie": "session=forged"},
        ):
            r = await c.get("/api/v1/help", headers=headers)
            assert r.status_code == 200, (headers, r.text)
            assert r.headers["cache-control"] == "no-store"
            assert r.json()["unverified_note"] == NOTE
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            r = await c.request(method, "/api/v1/help")
            assert r.status_code == 405, (method, r.status_code)
            assert NOTE not in r.text


# ====================================================================== все места выдачи


def _no_internal(payload: Any) -> None:
    dumped = json.dumps(payload, ensure_ascii=False)
    assert INTERNAL_NOTE not in dumped
    assert '"note"' not in dumped


async def test_internal_note_nowhere_and_not_stored(
    env: Env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Внутренняя ``note`` — ни в одном ответе и событии; текст пометки (и внутренней) — ни в
    ``safety_events``/``audit_log``, ни в журнале. Повтор ``crisis`` с ключом (АР-51) — тот же
    набор полей, признак, пометка и контакты, что живое событие и ``GET /help``."""
    caplog.set_level(logging.DEBUG)
    help_body = (await env.client.get("/api/v1/help")).json()
    _no_internal(help_body)
    _no_internal((await env.client.get("/api/v1/help/contacts")).json())
    anna, _ = await couple(env)

    # чат: живое событие и повтор с тем же ключом
    env.use(Model(safety="self_harm"))
    key = uuid.uuid4()
    body = env.mark("chat-crisis")
    _, first = await send(env, anna, body, key)  # type: ignore[arg-type]
    assert [n for n, _ in first] == ["accepted", "crisis"]
    live = first[-1][1]
    await env.rt.drain()
    _, again = await send(env, anna, body, key)  # type: ignore[arg-type]
    assert [n for n, _ in again] == ["accepted", "crisis"]
    replay = again[-1][1]
    for ev in (live, replay):
        assert_matches(ev, "ChatStreamCrisis")
        _no_internal(ev)
        assert ev["contacts"] == help_body["contacts"]
        assert (ev["verified_by_operator"], ev["unverified_note"]) == (False, NOTE)
    assert set(live) == set(replay)
    assert {k: live[k] for k in live if k != "replace"} == {
        k: replay[k] for k in replay if k != "replace"
    }
    hist = await env.client.get("/api/v1/chat/messages", headers=anna.headers)
    assert hist.status_code == 200
    _no_internal(hist.json())
    assert NOTE not in hist.text

    # черновик: кризис при создании
    resp = await create(env, anna)
    assert resp.status_code == 200, resp.text
    dc = resp.json()
    assert_matches(dc, "DraftCrisis")
    _no_internal(dc)
    assert (dc["verified_by_operator"], dc["unverified_note"]) == (False, NOTE)
    await env.rt.drain()

    async with env.engine.connect() as conn:
        rows = []
        for table in ("safety_events", "audit_log"):
            res = await conn.execute(text(f"SELECT to_jsonb(t)::text FROM {table} t"))
            rows += [r[0] for r in res]
        n_safety = (
            await conn.execute(
                text("SELECT count(*) FROM safety_events WHERE user_id = :u"), {"u": anna.id}
            )
        ).scalar_one()
    assert n_safety >= 1  # событие безопасности записано (только тип)
    stored = "\n".join(rows)
    assert NOTE not in stored and INTERNAL_NOTE not in stored
    assert "уточняется" not in stored.lower()
    logged = "\n".join(f"{r.getMessage()} {r.args!r}" for r in caplog.records)
    assert NOTE not in logged and INTERNAL_NOTE not in logged
    for label in env.marks:
        assert label not in logged


async def test_draft_regenerate_crisis_verified_list_has_no_note(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверенный список с непустой пометкой в файле: «Другой вариант» с кризисом и чат —
    ``unverified_note`` = null, текст пометки не уходит."""
    monkeypatch.setattr(
        help_mod,
        "HELP_CONTACTS",
        parse_help_contacts(_file(verified_by_operator=True, unverified_note="СЕКРЕТ-Б110")),
    )
    anna, _ = await couple(env)
    env.use(Model(env.mark("draft")))
    d = ok_draft(await create(env, anna))
    env.use(Model(safety="violence"))
    r = await env.client.post(f"{DRAFTS}/{d['id']}/regenerate", headers=anna.headers)
    assert r.status_code == 200, r.text
    assert_matches(r.json(), "DraftCrisis")
    assert r.json()["unverified_note"] is None and "СЕКРЕТ-Б110" not in r.text
    _, events = await send(env, anna, env.mark("chat"), uuid.uuid4())  # type: ignore[arg-type]
    assert events[-1][0] == "crisis"
    assert events[-1][1]["unverified_note"] is None
    assert events[-1][1]["verified_by_operator"] is True
    await env.rt.drain()


# ====================================================================== дефекты


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="A8-Б110-D1 (MINOR): одиночный суррогат в unverified_note проходит разбор файла, "
    "а GET /help отвечает 500 — помощь недоступна при старте без ошибки настройки",
)
async def test_lone_surrogate_note_is_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = '{"verified_by_operator": false, "unverified_note": "Уточняется \\ud800", ' + (
        '"contacts": [{"name": "n", "phone": "112", "description": "d"}]}'
    )
    try:
        parsed = parse_help_contacts(raw)
    except ConfigError:
        return  # ожидаемое поведение: отказ старта
    monkeypatch.setattr(help_mod, "HELP_CONTACTS", parsed)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/v1/help")
    assert resp.status_code == 200, resp.text

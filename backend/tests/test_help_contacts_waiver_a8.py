"""A8 — негативные проверки временного отступления АР-60 (флаг
``FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK``; решение оператора 2026-12-02; Б-109, Б-110).

Дополняет ``test_help_contacts_waiver.py`` (A2) тем, чего там нет:

- все способы задать флаг: регистр имени переменной, пробелы, «1/yes/on/TRUE», пустое,
  полноширинные цифры — и в процессе (``Settings``), и в настоящем процессе API;
- ``FEELINGS_ENV`` с пробелами, регистром, юникод-похожими буквами («stаging» с кириллической
  «а», «ѕtaging» с кириллической «ѕ», невидимый пробел нулевой ширины, полноширинные буквы);
- настоящий процесс API (``python -m uvicorn app.main:app``, как запускает его образ) под
  ``production``/``prod`` с флагом и проверенным/непроверенным списком (проверенный — копия
  ``app/`` с ``verified_by_operator: true``, продуктовый файл не трогается);
- точка входа комплекта стенда (``env-guard`` из ``infra/deploy/docker-compose.prod.yml``) и
  окружение ``api`` из ``docker compose config`` — для ПК (дополнение туннеля) и для стенда с
  флагом, вписанным в ``.env`` стенда;
- ``GET /help`` и событие ``crisis`` чата с флагом — без изменений, 112 на месте (Б-110:
  прежний ``GET /help/contacts`` удалён — 404);
- журнал: одно предупреждение за запуск, без содержимого списка;
- ``Start-Local.ps1`` (pwsh в среде нет) — модель разбора ``.env`` и решения скрипта по тексту.

ТЗ §9.3 (кризисный протокол, контакты помощи), принцип 7; ФТ-17 (раздел «Помощь»);
DECISIONS АР-33, АР-59, АР-60. Все данные выдуманы."""

# ruff: noqa: S603

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import ConfigError, Settings, get_settings
from app.core.crypto import generate_key_entry, parse_keyring
from app.core.limits import MemoryDailyLimit
from app.help import (
    HELP_CONTACTS,
    HELP_CONTACTS_PATH,
    HelpContacts,
    check_help_contacts_config,
    help_contacts,
    help_status,
)
from tests.test_help_contacts_waiver import (
    _compose_config,
    _docker_compose_ok,
    _env_values,
    _ps_code,
)

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
DEPLOY = ROOT / "infra" / "deploy"
PC = ROOT / "infra" / "tunnel" / "pc"
PROD_COMPOSE = DEPLOY / "docker-compose.prod.yml"
PROD_EXAMPLE = DEPLOY / ".env.prod.example"
PC_COMPOSE = PC / "docker-compose.tunnel.yml"
PC_EXAMPLE = PC / ".env.pc.example"
FLAG = "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK"
ACK_REFUSED = f"{FLAG} is allowed only with FEELINGS_ENV=staging"
AR33_REFUSED = "app/help_contacts.json is not verified by the operator (АР-33)"
STARTED = "Application startup complete"

UNVERIFIED = HelpContacts(
    contacts=HELP_CONTACTS.contacts,
    verified_by_operator=False,
    unverified_note=HELP_CONTACTS.unverified_note,  # Б-110: без пометки объект не создаётся
)
VERIFIED = HelpContacts(contacts=HELP_CONTACTS.contacts, verified_by_operator=True)

# Похожие на staging, но не staging (флаг обязан не действовать).
LOOKALIKE_ENVS = [
    "Staging",
    "STAGING",
    " staging",
    "staging ",
    "staging\t",
    "stаging",  # кириллическая «а»
    "ѕtaging",  # кириллическая «ѕ»
    "staginɡ",  # латинская «ɡ» (U+0261)
    "staging​",  # пробел нулевой ширины
    "ｓｔａｇｉｎｇ",  # полноширинные «ｓｔａｇｉｎｇ»
    "staging-pc",
    "staging,production",
]
TRUTHY = ["true", "1", "yes", "on", "TRUE", "Yes", "ON", "t", "Y", "y"]
FALSY = ["false", "0", "no", "off", "FALSE", "f", "n", "N"]
# Не булевы для pydantic: отказ старта (ошибка настройки), а не «молча выключено».
INVALID = ["", " true", "true ", "\ttrue", "true\n", " 1 ", "１", "tru", "да", "вкл", "2"]


def _contact_strings() -> list[str]:
    raw = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
    out = [raw["note"]]
    for c in raw["contacts"]:
        out += [c["name"], c["description"]]
    return out


def _clear_feelings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.upper().startswith("FEELINGS_"):
            monkeypatch.delenv(k)


# =========================================================== переменная: имя, значение (в процессе)


@pytest.mark.parametrize(
    "name",
    [FLAG, FLAG.lower(), "Feelings_Help_Contacts_Unverified_Ack", "feelings_HELP_contacts_unverified_ACK"],
)  # fmt: skip
def test_flag_name_any_case_outside_staging_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """pydantic-settings читает переменные без учёта регистра имени: флаг в любом регистре — тот
    же флаг, и вне staging он отклоняется (АР-60: «в prod флаг не действует»)."""
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv(name, "true")
    for env in ("production", "prod"):
        monkeypatch.setenv("FEELINGS_ENV", env)
        s = Settings(_env_file=None)
        assert s.help_contacts_unverified_ack is True
        with pytest.raises(ConfigError, match=ACK_REFUSED):
            check_help_contacts_config(s, UNVERIFIED)
        with pytest.raises(ConfigError, match=ACK_REFUSED):
            check_help_contacts_config(s, VERIFIED)


@pytest.mark.parametrize(
    "name",
    [f"{FLAG} ", f" {FLAG}", "HELP_CONTACTS_UNVERIFIED_ACK", "FEELINGS_HELP_CONTACT_UNVERIFIED_ACK",
     "FEELINGS_HELP_CONTACTS_UNVERIFIED", "FEELINGS_UNVERIFIED_ACK"],
)  # fmt: skip
def test_flag_name_misspelled_is_not_the_flag(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Имя с пробелом, без префикса или с опечаткой — не флаг: в staging с непроверенным списком —
    прежний отказ АР-33 (опечатка не открывает запуск)."""
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv("FEELINGS_ENV", "staging")
    monkeypatch.setenv(name, "true")
    s = Settings(_env_file=None)
    assert s.help_contacts_unverified_ack is False
    with pytest.raises(ConfigError, match=re.escape(AR33_REFUSED)):
        check_help_contacts_config(s, UNVERIFIED)


@pytest.mark.parametrize("raw", TRUTHY)
def test_flag_truthy_values(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv(FLAG, raw)
    monkeypatch.setenv("FEELINGS_ENV", "staging")
    s = Settings(_env_file=None)
    assert s.help_contacts_unverified_ack is True
    check_help_contacts_config(s, UNVERIFIED)
    monkeypatch.setenv("FEELINGS_ENV", "production")
    with pytest.raises(ConfigError, match=ACK_REFUSED):
        check_help_contacts_config(Settings(_env_file=None), UNVERIFIED)


@pytest.mark.parametrize("raw", FALSY)
def test_flag_falsy_values_keep_ar33(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv(FLAG, raw)
    for env in ("staging", "production"):
        monkeypatch.setenv("FEELINGS_ENV", env)
        s = Settings(_env_file=None)
        assert s.help_contacts_unverified_ack is False
        with pytest.raises(ConfigError, match=re.escape(AR33_REFUSED)):
            check_help_contacts_config(s, UNVERIFIED)


@pytest.mark.parametrize("raw", INVALID, ids=repr)
def test_flag_invalid_values_refuse_settings(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """Пустое значение, пробелы вокруг, перевод строки, полноширинная «１», русские слова —
    ошибка настройки (сервис не стартует), а не «включено» и не «молча выключено»."""
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv("FEELINGS_ENV", "staging")
    monkeypatch.setenv(FLAG, raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("env", LOOKALIKE_ENVS, ids=repr)
@pytest.mark.parametrize("contacts", [UNVERIFIED, VERIFIED], ids=["unverified", "verified"])
def test_lookalike_env_from_environment_refused(
    monkeypatch: pytest.MonkeyPatch, env: str, contacts: HelpContacts
) -> None:
    """FEELINGS_ENV из окружения (а не аргументом конструктора): регистр, пробелы, юникод-двойники
    и составные значения — не staging; флаг отклоняется (pydantic не нормализует строку)."""
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv("FEELINGS_ENV", env)
    monkeypatch.setenv(FLAG, "true")
    s = Settings(_env_file=None)
    assert s.env == env and s.env != "staging"
    with pytest.raises(ConfigError, match=ACK_REFUSED):
        check_help_contacts_config(s, contacts)


def test_flag_from_dotenv_file_outside_staging_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Флаг из файла ``.env`` (Settings читает его из текущего каталога) действует так же, как из
    окружения: вне staging — отказ."""
    _clear_feelings_env(monkeypatch)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"FEELINGS_ENV=production\n{FLAG}=true\n", encoding="utf-8")
    s = Settings(_env_file=str(dotenv))
    assert s.env == "production" and s.help_contacts_unverified_ack is True
    with pytest.raises(ConfigError, match=ACK_REFUSED):
        check_help_contacts_config(s, UNVERIFIED)


@pytest.mark.parametrize(
    "order",
    [
        pytest.param(("staging_first",), id="lower-staging-then-upper-production"),
        # A8-АР60-D1 закрыт (A2): у двойников имени точное FEELINGS_ENV побеждает
        # (app.config.fold_case_twins).
        pytest.param(("production_first",), id="upper-production-then-lower-staging"),
    ],
)
def test_upper_feelings_env_production_wins_over_lowercase_twin(
    monkeypatch: pytest.MonkeyPatch, order: tuple[str]
) -> None:
    """АР-60: «в prod флаг не действует». Если в окружении процесса ``FEELINGS_ENV=production``
    (так его видит и точка входа ``env-guard``), флаг не должен действовать, даже если рядом
    оказалась строчная ``feelings_env=staging``."""
    _clear_feelings_env(monkeypatch)
    if order == ("staging_first",):
        monkeypatch.setenv("feelings_env", "staging")
        monkeypatch.setenv("FEELINGS_ENV", "production")
    else:
        monkeypatch.setenv("FEELINGS_ENV", "production")
        monkeypatch.setenv("feelings_env", "staging")
    monkeypatch.setenv(FLAG, "true")
    with pytest.raises(ConfigError, match=ACK_REFUSED):
        check_help_contacts_config(Settings(_env_file=None), UNVERIFIED)


# ====================================================================== настоящий процесс API


@dataclass
class Run:
    started: bool
    rc: int | None
    out: str
    body: Any = None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


KEYS = generate_key_entry("k1")


def _base_env(pythonpath: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(pythonpath),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
    }


def _api_env(env: str | None, **extra: str) -> dict[str, str]:
    out = {
        "FEELINGS_TELEGRAM_BOT_TOKEN": "123456:a8-waiver-not-a-token",
        "FEELINGS_SESSION_SECRET": "s" * 40,
        "FEELINGS_BOT_USERNAME": "A8_waiver_bot",
        "FEELINGS_TELEGRAM_WEBHOOK_SECRET": "a8-waiver-webhook-" + "w" * 20,
        "FEELINGS_WEBAPP_URL": "https://a8-waiver.example.test/",
        "FEELINGS_ENCRYPTION_KEYS": KEYS,
        "FEELINGS_ENCRYPTION_KEY_ID": "k1",
        "FEELINGS_DATABASE_URL": "postgresql+asyncpg://feelings_api:x@127.0.0.1:1/none",
        "FEELINGS_REDIS_URL": "redis://127.0.0.1:1/0",
    }
    if env is not None:
        out["FEELINGS_ENV"] = env
    return out | extra


def _serve(
    env: dict[str, str], cwd: Path, *, prefix: tuple[str, ...] = (), timeout: float = 40.0
) -> Run:
    """Запуск ``uvicorn app.main:app`` отдельным процессом (как команда сервиса ``api``): ждём
    «Application startup complete» или выхода; при старте — ``GET /help`` по HTTP (в ``body`` —
    его ``contacts``); прежний ``GET /help/contacts`` — 404 (Б-110)."""
    port = _free_port()
    cmd = [*prefix, sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
           "--port", str(port), "--no-server-header"]  # fmt: skip
    proc = subprocess.Popen(
        cmd, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
    )  # fmt: skip
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    out: list[str] = []
    started = False
    body: Any = None
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            out.append(line)
            if STARTED in line:
                started = True
                r = httpx.get(f"http://127.0.0.1:{port}/api/v1/help", timeout=10)
                assert r.status_code == 200, r.text
                assert r.headers["cache-control"] == "no-store"
                full = r.json()
                assert set(full) == {"contacts", "verified_by_operator", "unverified_note"}
                body = full["contacts"]
                old = httpx.get(f"http://127.0.0.1:{port}/api/v1/help/contacts", timeout=10)
                assert old.status_code == 404, old.text
                break
        else:
            pytest.fail("процесс API не стартовал и не завершился за отведённое время")
    finally:
        if proc.poll() is None:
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
    return Run(started, proc.returncode, "".join(out), body)


@pytest.fixture(scope="module")
def verified_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Копия ``backend/app`` с проверенным списком (тот же состав, ``verified_by_operator: true``)
    — продуктовый файл не меняется."""
    dst = tmp_path_factory.mktemp("verified_backend")
    shutil.copytree(BACKEND / "app", dst / "app", ignore=shutil.ignore_patterns("__pycache__"))
    path = dst / "app" / "help_contacts.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["verified_by_operator"] = True
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return dst


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    """Пустой рабочий каталог: ``.env`` из каталога разработчика в процесс не попадает."""
    d = tmp_path / "cwd"
    d.mkdir()
    return d


def _assert_no_list_content(out: str) -> None:
    for s in _contact_strings():
        assert s not in out, s


def _warnings(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if FLAG in ln or "NOT verified" in ln]


def _assert_started_with_one_warning(run: Run) -> None:
    assert run.started, run.out
    warns = _warnings(run.out)
    assert len(warns) == 1, warns
    assert "NOT verified" in warns[0] and "АР-60" in warns[0] and "Б-109" in warns[0]
    _assert_no_list_content(run.out)
    assert run.body == help_contacts()
    assert [c["phone"] for c in run.body] == ["112"]
    for item in run.body:
        assert set(item) <= {"name", "phone", "description", "round_the_clock"}


def _assert_refused(run: Run, message: str) -> None:
    assert not run.started, run.out
    assert run.rc not in (None, 0), run.out
    assert message in run.out, run.out
    _assert_no_list_content(run.out)


@pytest.mark.parametrize("env", ["production", "prod", None], ids=["production", "prod", "unset"])
@pytest.mark.parametrize("ack", ["true", "yes", "1"])
def test_process_production_with_flag_unverified_refused(
    run_dir: Path, env: str | None, ack: str
) -> None:
    """Процесс API под production (и без FEELINGS_ENV — по умолчанию production) с флагом и
    непроверенным списком не стартует."""
    run = _serve(_base_env(BACKEND) | _api_env(env, **{FLAG: ack}), run_dir)
    _assert_refused(run, ACK_REFUSED)


@pytest.mark.parametrize("env", ["production", "prod"])
def test_process_production_with_flag_verified_refused(
    run_dir: Path, verified_tree: Path, env: str
) -> None:
    """Даже с проверенным списком флаг в production — отказ (флаг не доживает до продуктива)."""
    run = _serve(_base_env(verified_tree) | _api_env(env, **{FLAG: "true"}), run_dir)
    _assert_refused(run, ACK_REFUSED)


def test_process_production_verified_without_flag_starts(
    run_dir: Path, verified_tree: Path
) -> None:
    """Контроль: production + проверенный список без флага — старт без предупреждений АР-60."""
    run = _serve(_base_env(verified_tree) | _api_env("production"), run_dir)
    assert run.started, run.out
    assert _warnings(run.out) == []
    assert [c["phone"] for c in run.body] == ["112"]


def test_process_production_unverified_without_flag_refused(run_dir: Path) -> None:
    run = _serve(_base_env(BACKEND) | _api_env("production"), run_dir)
    _assert_refused(run, AR33_REFUSED)


@pytest.mark.parametrize("ack", ["true", "1", "yes", "on", "TRUE"])
def test_process_staging_with_flag_starts_one_warning_same_list(run_dir: Path, ack: str) -> None:
    run = _serve(_base_env(BACKEND) | _api_env("staging", **{FLAG: ack}), run_dir)
    _assert_started_with_one_warning(run)


def test_process_staging_lowercase_flag_name_also_works(run_dir: Path) -> None:
    """Фиксация поведения: имя флага без учёта регистра (pydantic-settings). Вне staging то же
    имя отклоняется — см. ``test_process_lowercase_flag_name_production_refused``."""
    run = _serve(_base_env(BACKEND) | _api_env("staging", **{FLAG.lower(): "true"}), run_dir)
    _assert_started_with_one_warning(run)


def test_process_lowercase_flag_name_production_refused(run_dir: Path) -> None:
    run = _serve(_base_env(BACKEND) | _api_env("production", **{FLAG.lower(): "true"}), run_dir)
    _assert_refused(run, ACK_REFUSED)


@pytest.mark.parametrize("env", ["Staging", " staging", "stаging", "ѕtaging", "staging​"], ids=repr)
def test_process_lookalike_env_with_flag_refused(run_dir: Path, env: str) -> None:
    run = _serve(_base_env(BACKEND) | _api_env(env, **{FLAG: "true"}), run_dir)
    _assert_refused(run, ACK_REFUSED)


@pytest.mark.parametrize("ack", ["", " true", "true "], ids=repr)
def test_process_staging_invalid_flag_value_refused(run_dir: Path, ack: str) -> None:
    run = _serve(_base_env(BACKEND) | _api_env("staging", **{FLAG: ack}), run_dir)
    assert not run.started and run.rc not in (None, 0), run.out
    assert "help_contacts_unverified_ack" in run.out
    _assert_no_list_content(run.out)


def test_process_dotenv_in_cwd_with_flag_production_refused(run_dir: Path) -> None:
    """Флаг, оставленный в ``.env`` рабочего каталога (Settings читает ``.env``), при production в
    окружении — отказ старта."""
    (run_dir / ".env").write_text(f"{FLAG}=true\n", encoding="utf-8")
    run = _serve(_base_env(BACKEND) | _api_env("production"), run_dir)
    _assert_refused(run, ACK_REFUSED)


# ============================================== точка входа стенда и окружение api (docker compose)


def _write_env(
    tmp: Path, template: Path, *, set_: dict[str, str] | None = None,
    drop: tuple[str, ...] = (), extra_lines: tuple[str, ...] = (),
) -> Path:  # fmt: skip
    values = {k: (v or "x" * 40) for k, v in _env_values(template).items()}
    values |= (
        {
            "FEELINGS_DOMAIN": "203.0.113.10",
            "FEELINGS_TLS": "internal",
            "VPS_HOST": "203.0.113.10",
            "TUNNEL_KEY_DIR": str(tmp / "key"),
            "FEELINGS_SECRETS_DIR": str(tmp / "secrets"),
            "FEELINGS_BOT_USERNAME": "A8_waiver_bot",
            "FEELINGS_ENCRYPTION_KEYS": KEYS,
            "FEELINGS_ENCRYPTION_KEY_ID": "k1",
            "FEELINGS_ADMIN_TOKEN_SHA256": "",  # пусто — админ-API закрыт (иначе отказ по другой причине)
        }
        | (set_ or {})
    )
    for k in drop:
        values.pop(k, None)
    path = tmp / f".env-{uuid.uuid4().hex[:8]}"
    body = "".join(f"{k}={v}\n" for k, v in values.items()) + "".join(f"{x}\n" for x in extra_lines)
    path.write_text(body, encoding="utf-8")
    return path


def _api_service(env_file: Path, *files: Path) -> dict[str, Any]:
    cfg = _compose_config(env_file, *files)
    svc: dict[str, Any] = cfg["services"]["api"]
    return svc


def _through_entrypoint(svc: dict[str, Any], cwd: Path) -> Run:
    """Процесс API под точкой входа ``env-guard`` из комплекта стенда с окружением ``api`` из
    ``docker compose config`` (адреса БД/Redis — внутренние имена compose, при старте не нужны)."""
    entry = svc["entrypoint"]
    assert entry[0] == "/bin/sh" and entry[1] == "-c" and entry[3] == "env-guard", entry
    env = _base_env(BACKEND) | {k: str(v) for k, v in (svc.get("environment") or {}).items()}
    # ``docker compose config`` печатает экранирование «$$» как есть; в контейнер уходит «$».
    script = entry[2].replace("$$", "$")
    assert '"$FEELINGS_ENV"' in script, script
    return _serve(env, cwd, prefix=("/bin/sh", "-c", script, "env-guard"))


needs_compose = pytest.mark.skipif(not _docker_compose_ok(), reason="нет docker compose")


@needs_compose
def test_pc_production_with_flag_passes_guard_but_api_refuses(
    tmp_path: Path, run_dir: Path
) -> None:
    """ПК: оператор сменил FEELINGS_ENV на production, флаг остался — точка входа пропускает
    (production допустим), сам API отказывает из-за флага."""
    svc = _api_service(
        _write_env(tmp_path, PC_EXAMPLE, set_={"FEELINGS_ENV": "production"}),
        PROD_COMPOSE, PC_COMPOSE,
    )  # fmt: skip
    assert svc["environment"][FLAG] == "true" and svc["environment"]["FEELINGS_ENV"] == "production"
    run = _through_entrypoint(svc, run_dir)
    assert run.rc != 64, run.out
    _assert_refused(run, ACK_REFUSED)


@needs_compose
@pytest.mark.parametrize("env", ["dev", "local", "test", "Staging"])
def test_pc_non_stand_env_stopped_by_entrypoint(tmp_path: Path, run_dir: Path, env: str) -> None:
    svc = _api_service(
        _write_env(tmp_path, PC_EXAMPLE, set_={"FEELINGS_ENV": env}), PROD_COMPOSE, PC_COMPOSE
    )
    run = _through_entrypoint(svc, run_dir)
    assert not run.started and run.rc == 64, run.out


@needs_compose
def test_pc_staging_with_flag_starts_through_entrypoint(tmp_path: Path, run_dir: Path) -> None:
    svc = _api_service(_write_env(tmp_path, PC_EXAMPLE), PROD_COMPOSE, PC_COMPOSE)
    assert svc["environment"][FLAG] == "true"
    _assert_started_with_one_warning(_through_entrypoint(svc, run_dir))


@needs_compose
@pytest.mark.parametrize(
    ("drop", "extra"),
    [
        ((FLAG,), ()),  # строку удалили (как велит Б-109)
        ((FLAG,), (f"{FLAG.lower()}=true",)),  # строчное имя в .env: compose различает регистр
        ((FLAG,), (f"{FLAG}=",)),  # пустое значение: «:-false»
    ],
    ids=["removed", "lowercase-name", "empty"],
)
def test_pc_without_effective_flag_refused_ar33(
    tmp_path: Path, run_dir: Path, drop: tuple[str, ...], extra: tuple[str, ...]
) -> None:
    svc = _api_service(
        _write_env(tmp_path, PC_EXAMPLE, drop=drop, extra_lines=extra), PROD_COMPOSE, PC_COMPOSE
    )
    assert svc["environment"][FLAG] == "false"
    _assert_refused(_through_entrypoint(svc, run_dir), AR33_REFUSED)


@needs_compose
@pytest.mark.parametrize("env", ["staging", "production"])
def test_stand_flag_in_dotenv_does_not_reach_api(tmp_path: Path, run_dir: Path, env: str) -> None:
    """Стенд (только docker-compose.prod.yml): флаг в .env стенда — в любом регистре — до api не
    доходит; API с непроверенным списком не стартует (АР-33), как до АР-60."""
    env_file = _write_env(
        tmp_path, PROD_EXAMPLE, set_={"FEELINGS_ENV": env, FLAG: "true"},
        extra_lines=(f"{FLAG.lower()}=true",),
    )  # fmt: skip
    cfg = _compose_config(env_file, PROD_COMPOSE)
    for name, s in cfg["services"].items():
        names = {k.upper() for k in (s.get("environment") or {})}
        assert FLAG not in names, name
    svc = cfg["services"]["api"]
    _assert_refused(_through_entrypoint(svc, run_dir), AR33_REFUSED)


def test_stand_compose_has_no_env_file() -> None:
    """В комплекте стенда нет ``env_file:`` — переменные из ``.env`` (в т.ч. флаг в любом
    регистре) в контейнеры попадают только через явный список ``environment``."""
    for path in (PROD_COMPOSE, PC_COMPOSE):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*env_file\s*:", text, flags=re.M), path


def test_backend_image_excludes_dotenv() -> None:
    """Settings читает ``.env`` из рабочего каталога: в образ сервера ``.env`` не копируется,
    значит флаг не попадёт в контейнер мимо ``environment``."""
    ignore = (ROOT / "infra" / "backend.Dockerfile.dockerignore").read_text(encoding="utf-8")
    assert "**/.env" in ignore.splitlines() and "**/.env.*" in ignore.splitlines()


def test_only_api_checks_help_contacts() -> None:
    """Проверка контактов — только в старте API (``app.main``); воркеры её не вызывают, а флаг
    на ПК передаётся только api — расхождения нет."""
    users = sorted(
        p.relative_to(BACKEND / "app").as_posix()
        for p in (BACKEND / "app").rglob("*.py")
        if "check_help_contacts_config(" in p.read_text(encoding="utf-8")
    )
    assert users == ["help.py", "main.py"]


# ========================================================= ответы клиенту с флагом: help и crisis


def _ack_settings() -> Settings:
    from tests.test_auth_api import SECRET, TOKEN
    from tests.test_couple_api import BOT

    return Settings(
        _env_file=None,
        env="staging",
        help_contacts_unverified_ack=True,
        telegram_bot_token=SecretStr(TOKEN),
        session_secret=SecretStr(SECRET),
        session_ttl_s=600,
        bot_username=BOT,
    )


@pytest.fixture
async def ack_env(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[Any]:
    """Как ``env`` из test_chat_api, но настройки сервиса — staging с флагом АР-60."""
    from app.api.chat import ChatRuntime
    from app.main import app
    from tests.test_chat_api import Box, Env, models, stub

    settings = _ack_settings()
    check_help_contacts_config(settings)  # с флагом в staging сервис стартует
    keys = parse_keyring(generate_key_entry("k1"), "k1")
    rt = ChatRuntime(models=models(stub()), limiter=MemoryDailyLimit())
    prev = (app.state.sessionmaker, app.state.keyring, app.state.chat)
    app.state.sessionmaker, app.state.keyring, app.state.chat = sessionmaker, keys, rt
    app.dependency_overrides[get_settings] = lambda: settings
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield Env(c, rt, Box(), keys, sessionmaker)
    await rt.drain()
    app.dependency_overrides.clear()
    app.state.sessionmaker, app.state.keyring, app.state.chat = prev


@pytest.mark.parametrize("category", ["self_harm", "violence"])
async def test_chat_crisis_event_with_flag_unchanged(ack_env: Any, category: str) -> None:
    """Флаг АР-60 не меняет ответ клиенту: событие ``crisis`` под staging+флаг совпадает с
    событием того же кризиса без флага (настройки ``test``) во всём, кроме ``message_id``, —
    контакты, признак проверки и пометка (Б-110), текст протокола, ``replace``. Контакты — тот
    же список, что в ``GET /help`` и ``help_contacts()``; 112 на месте; признак и пометка
    — те же, что ``GET /help``; внутренней пометки ``note`` в событии нет."""
    from app.main import app
    from tests.test_chat_api import _person, mark, post, stub

    async def crisis_event() -> dict[str, Any]:
        ack_env.use(stub(category=category))
        anna = await _person(ack_env.client)
        _, events = await post(ack_env, anna, mark("crisis-ack"))
        assert [n for n, _ in events] == ["crisis"]
        event: dict[str, Any] = events[0][1]
        assert event["message_id"]
        return event

    flagged_settings = app.dependency_overrides[get_settings]()
    assert flagged_settings.help_contacts_unverified_ack is True
    with_flag = await crisis_event()
    with_flag_help = (await ack_env.client.get("/api/v1/help")).json()
    plain = flagged_settings.model_copy(
        update={"env": "test", "help_contacts_unverified_ack": False}
    )
    check_help_contacts_config(plain)
    app.dependency_overrides[get_settings] = lambda: plain
    without_flag = await crisis_event()
    without_flag_help = (await ack_env.client.get("/api/v1/help")).json()

    def drop_id(e: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in e.items() if k != "message_id"}

    assert drop_id(with_flag) == drop_id(without_flag)
    assert with_flag_help == without_flag_help
    assert with_flag_help["contacts"] == without_flag_help["contacts"] == help_contacts()
    assert with_flag["contacts"] == help_contacts() == with_flag_help["contacts"]
    assert [c["phone"] for c in with_flag["contacts"]] == ["112"]
    raw = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
    assert raw["note"] not in json.dumps(with_flag, ensure_ascii=False)
    for key in ("verified_by_operator", "unverified_note"):
        assert with_flag[key] == with_flag_help[key], key
    assert (with_flag["verified_by_operator"], with_flag["unverified_note"]) == (
        False,
        raw["unverified_note"],
    )


async def test_help_contacts_with_flag_equals_without(ack_env: Any) -> None:
    """``GET /help`` под настройками staging+флаг — список байт в байт как ``help_contacts()``,
    признак и пометка — как ``help_status()``; заголовок ``Authorization`` не нужен (публичный
    путь). Прежний ``GET /help/contacts`` удалён (Б-110) — 404."""
    r = await ack_env.client.get("/api/v1/help")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"contacts": help_contacts(), **help_status()}
    assert [c["phone"] for c in r.json()["contacts"]] == ["112"]
    assert (await ack_env.client.get("/api/v1/help/contacts")).status_code == 404


# ======================================================================= журнал: один раз, без списка


def test_repeated_checks_one_warning_each_without_contacts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Каждый запуск — ровно одно предупреждение уровня WARNING (не ERROR), без телефонов,
    названий, описаний и пометки из файла."""
    import logging

    caplog.set_level(logging.DEBUG, logger="app.help")
    s = Settings(_env_file=None, env="staging", help_contacts_unverified_ack=True)
    for i in range(1, 4):
        check_help_contacts_config(s, UNVERIFIED)
        recs = [r for r in caplog.records if r.name == "app.help"]
        assert len(recs) == i and all(r.levelno == logging.WARNING for r in recs)
    for r in caplog.records:
        msg = r.getMessage()
        assert "112" not in msg
        for s_ in _contact_strings():
            assert s_ not in msg
        assert r.args in ((), None)


# ============================================================ Start-Local.ps1 (модель по тексту)

PS_TRUE = re.compile(r"^(?i:1|on|t|true|y|yes)$")


def _ps_block() -> str:
    code = _ps_code("Start-Local.ps1")
    return code[code.index("$contacts = Get-Content") : code.index("Invoke-Dc build")]


def test_ps_regex_literal_matches_model() -> None:
    """Модель ниже опирается на ровно этот текст скрипта: регулярное выражение, ``-match``
    (без учёта регистра), ``-cne 'staging'`` (с учётом регистра), чтение ``.env`` через
    ``Read-DotEnv`` в хеш-таблицу с ``StringComparer.Ordinal`` (ключи с учётом регистра, как в
    compose), разбор кавычек, «export», «=»/«:» и « #» — как в ``_ps_read_dotenv``."""
    block = _ps_block()
    assert f"\"$($cfg['{FLAG}'])\" -match '^(?i:1|on|t|true|y|yes)$'" in block
    assert "$cfg['FEELINGS_ENV'] -cne 'staging'" in block
    common = (PC / "_Common.ps1").read_text(encoding="utf-8-sig")
    reader = common[common.index("function Read-DotEnv") :]
    reader = reader[: reader.index("\n}\n")]
    assert "$values = [Collections.Hashtable]::new([StringComparer]::Ordinal)" in reader
    assert "@{}" not in reader
    for literal in (
        "$line = $raw.Trim()",
        "if ($line -eq '' -or $line.StartsWith('#')) { continue }",
        "if ($line -cmatch '^export\\s+') { $line = $line.Substring($Matches[0].Length) }",
        "$i = $line.IndexOfAny([char[]]'=:')",
        "if ($i -lt 1) { continue }",
        "$name = $line.Substring(0, $i).Trim()",
        "$rest = $line.Substring($i + 1).Trim()",
        """if ($rest.StartsWith("'") -and $rest.IndexOf("'", 1) -gt 0) {""",
        """$value = $rest.Substring(1, $rest.IndexOf("'", 1) - 1)""",
        """[regex]::Match($rest, '^"((?:[^"\\\\]|\\\\.)*)"')""",
        "[regex]::Replace($m.Groups[1].Value, '\\\\(.)', $unescape)",
        "$c = $rest.IndexOf(' #')",
        "$value = if ($c -ge 0) { $rest.Substring(0, $c).TrimEnd() } else { $rest }",
        "$values[$name] = $value",
        "switch -CaseSensitive ($e.Groups[1].Value) {",
        """'n' { "`n" } 'r' { "`r" } 't' { "`t" }""",
        """'"' { '"' } '\\' { '\\' } '$' { '$' }""",
        "default { $e.Value }",
    ):
        assert literal in reader, literal


@pytest.mark.parametrize(
    "raw", [*TRUTHY, *FALSY, "", "maybe", "2", "１", "да", "TrUe", "yES", "oN"], ids=repr
)
def test_ps_truthy_set_equals_server(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """После ``Trim()`` в скрипте и в compose (для значения без кавычек) скрипт считает флаг
    включённым ровно тогда, когда сервер получает ``True``."""
    value = raw.strip()
    ps = bool(PS_TRUE.match(value))
    _clear_feelings_env(monkeypatch)
    monkeypatch.setenv(FLAG, value)
    try:
        server = Settings(_env_file=None).help_contacts_unverified_ack is True
    except ValidationError:
        server = False
    assert ps is server


_PS_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "$": "$"}


def _ps_read_dotenv(text: str) -> dict[str, str]:
    """Модель ``Read-DotEnv`` (после A8-АР60-D2): как docker compose — имя с учётом регистра,
    последняя запись побеждает, «export », разделитель «=» или «:», кавычки '…' и "…" снимаются,
    без кавычек « #…» — комментарий. ``str.strip()`` — как ``Trim()`` .NET для этих строк."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if m := re.match(r"export\s+", line):
            line = line[m.end() :]
        i = min((j for j in (line.find("="), line.find(":")) if j >= 0), default=-1)
        if i < 1:
            continue
        name, rest = line[:i].strip(), line[i + 1 :].strip()
        if rest.startswith("'") and rest.find("'", 1) > 0:
            value = rest[1 : rest.find("'", 1)]
        elif rest.startswith('"') and (q := re.match(r'"((?:[^"\\]|\\.)*)"', rest)):
            value = re.sub(r"\\(.)", lambda e: _PS_ESCAPES.get(e.group(1), e.group(0)), q.group(1))
        else:
            c = rest.find(" #")
            value = rest[:c].rstrip() if c >= 0 else rest
        out[name] = value
    return out


def _ps_decision(text: str, verified: bool) -> str:
    """Модель блока Start-Local: ``refuse-ack`` / ``refuse-ar33`` / ``warn`` / ``ok``."""
    cfg = _ps_read_dotenv(text)
    ack = bool(PS_TRUE.match(cfg.get(FLAG, "")))
    if ack and cfg.get("FEELINGS_ENV") != "staging":
        return "refuse-ack"
    if not verified:
        return "warn" if ack else "refuse-ar33"
    return "ok"


ENV_VARIANTS: dict[str, str] = {
    "template": f"FEELINGS_ENV=staging\n{FLAG}=true\n",
    "production": f"FEELINGS_ENV=production\n{FLAG}=true\n",
    "spaces": f"FEELINGS_ENV= staging \n{FLAG}= true \n",
    "quoted-flag": f'FEELINGS_ENV=staging\n{FLAG}="true"\n',
    "comment-after": f"FEELINGS_ENV=staging\n{FLAG}=true # АР-60\n",
    "export": f"FEELINGS_ENV=staging\nexport {FLAG}=true\n",
    "quoted-env": f'FEELINGS_ENV="staging"\n{FLAG}=true\n',
    "env-twice-last-prod": f"FEELINGS_ENV=staging\n{FLAG}=true\nFEELINGS_ENV=production\n",
    "lower-env-twin": f"FEELINGS_ENV=production\nfeelings_env=staging\n{FLAG}=true\n",
    "lowercase-flag": f"FEELINGS_ENV=staging\n{FLAG.lower()}=true\n",
    "cyrillic-env": f"FEELINGS_ENV=stаging\n{FLAG}=true\n",
    "single-quoted": f"FEELINGS_ENV='staging'\n{FLAG}='true' # АР-60\n",
    "escaped-quoted-env": f'FEELINGS_ENV="stag\\ing"\n{FLAG}=true\n',
    "lower-env-only": f"feelings_env=staging\n{FLAG}=true\n",
    "tab-comment": f"FEELINGS_ENV=staging\n{FLAG}=true\t# АР-60\n",
    "colon": f"FEELINGS_ENV: staging\n{FLAG}: true\n",
}


def _compose_api_env(tmp: Path, text: str) -> dict[str, str]:
    cfg_file = tmp / "c.yml"
    cfg_file.write_text(
        "services:\n  api:\n    image: x\n    environment:\n"
        "      FEELINGS_ENV: ${FEELINGS_ENV:-}\n"
        f"      {FLAG}: ${{{FLAG}:-false}}\n",
        encoding="utf-8",
    )
    env_file = tmp / f"e-{uuid.uuid4().hex[:6]}.env"
    env_file.write_text(text, encoding="utf-8")
    cfg = _compose_config(env_file, cfg_file)
    return {k: str(v) for k, v in cfg["services"]["api"]["environment"].items()}


def _server_decision(api_env: dict[str, str], verified: bool) -> str:
    try:
        s = Settings(
            _env_file=None,
            env=api_env["FEELINGS_ENV"],
            help_contacts_unverified_ack=api_env[FLAG],
        )
        check_help_contacts_config(s, VERIFIED if verified else UNVERIFIED)
    except (ConfigError, ValidationError):
        return "refuse"
    return "start"


@needs_compose
@pytest.mark.parametrize("variant", list(ENV_VARIANTS))
@pytest.mark.parametrize("verified", [False, True], ids=["unverified", "verified"])
def test_ps_and_api_never_open_unverified_outside_staging(
    tmp_path: Path, variant: str, verified: bool
) -> None:
    """Инвариант для любого варианта ``.env`` ПК: ни скрипт, ни API не допускают непроверенный
    список вне точного staging; если API стартует с непроверенным списком — окружение api ровно
    ``staging``, а флаг включён."""
    text = ENV_VARIANTS[variant]
    api_env = _compose_api_env(tmp_path, text)
    server = _server_decision(api_env, verified)
    if server == "start" and not verified:
        assert api_env["FEELINGS_ENV"] == "staging"
        assert PS_TRUE.match(api_env[FLAG])
    ps = _ps_decision(text, verified)
    if ps == "warn":
        assert _ps_read_dotenv(text)["FEELINGS_ENV"] == "staging"


@needs_compose
@pytest.mark.parametrize(
    "variant",
    [
        "template",
        "production",
        "spaces",
        "env-twice-last-prod",
        # A8-АР60-D2 и ревью MINOR-4 закрыты (A2): Read-DotEnv читает .env как compose —
        # имена с учётом регистра, кавычки снимаются, « #…» без кавычек — комментарий, «export ».
        "lowercase-flag",
        "quoted-flag",
        "quoted-env",
        "comment-after",
        "export",
        "lower-env-twin",
        "cyrillic-env",
        "single-quoted",
        "escaped-quoted-env",
        "lower-env-only",
        "tab-comment",
        "colon",
    ],
)
def test_ps_decision_agrees_with_api(tmp_path: Path, variant: str) -> None:
    """Предварительная проверка скрипта совпадает с решением API (непроверенный список):
    «warn» ⇔ API стартует. Расхождения в безопасную сторону (кавычки, комментарий, export —
    скрипт отказывает, API бы стартовал) здесь не перечислены: см. отчёт A8."""
    text = ENV_VARIANTS[variant]
    ps = _ps_decision(text, verified=False)
    server = _server_decision(_compose_api_env(tmp_path, text), verified=False)
    assert (ps == "warn") is (server == "start"), (ps, server)


def test_ps_guard_rejects_flag_with_verified_list_outside_staging() -> None:
    """Как и сервер: флаг вне staging — отказ скрипта ещё до проверки списка, даже если список
    проверен."""
    assert _ps_decision(ENV_VARIANTS["production"], verified=True) == "refuse-ack"
    assert _ps_decision(ENV_VARIANTS["cyrillic-env"], verified=True) == "refuse-ack"
    assert _ps_decision(ENV_VARIANTS["template"], verified=True) == "ok"
    block = _ps_block()
    guard = block.index("if ($unverifiedAck -and $cfg['FEELINGS_ENV'] -cne 'staging')")
    assert guard < block.index("if (-not $contacts.verified_by_operator)")
    tail = block[guard:]
    assert tail.index("exit 2") < tail.index("if (-not $contacts.verified_by_operator)")

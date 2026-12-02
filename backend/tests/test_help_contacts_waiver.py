"""АР-60 (решение оператора 2026-12-02; Б-109): временное отступление от АР-33 для тестового
запуска на ПК (АР-59, docs/LOCAL.md).

Проверяется:
- ``check_help_contacts_config``: непроверенный список допускается только при
  ``FEELINGS_ENV=staging`` и явном ``FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK``; без флага staging —
  отказ (АР-33, как раньше); флаг при любом другом окружении (production, prod, опечатки,
  dev/test/local) — отказ с понятной ошибкой; dev/test/local без флага — как раньше;
- предупреждение в журнале при старте — одно, без контактов и текстов;
- запуск сервиса (lifespan) с флагом в staging проходит, в production — отказ;
- ответы ``GET /help`` от флага не зависят (только 112, тот же список, что в ``crisis``);
- шаблоны и compose: флаг только в шаблоне ПК и дополнении для ПК (только у api); в комплекте
  стенда и его шаблоне флага нет; ``Start-Local.ps1`` вместо отказа предупреждает, но флаг вне
  staging отклоняет; LOCAL.md и DECISIONS — пометка АР-60/Б-109.

Все данные выдуманы."""

# ruff: noqa: S603

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import ConfigError, Settings, get_settings
from app.help import (
    HELP_CONTACTS,
    HELP_CONTACTS_PATH,
    HelpContacts,
    check_help_contacts_config,
    help_contacts,
)

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "deploy"
PC = ROOT / "infra" / "tunnel" / "pc"
PROD_COMPOSE = DEPLOY / "docker-compose.prod.yml"
PROD_EXAMPLE = DEPLOY / ".env.prod.example"
PC_COMPOSE = PC / "docker-compose.tunnel.yml"
PC_EXAMPLE = PC / ".env.pc.example"
FLAG = "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK"
LOGGER = "app.help"

UNVERIFIED = HelpContacts(
    contacts=HELP_CONTACTS.contacts,
    verified_by_operator=False,
    unverified_note=HELP_CONTACTS.unverified_note,  # Б-110: без пометки объект не создаётся
)
VERIFIED = HelpContacts(contacts=HELP_CONTACTS.contacts, verified_by_operator=True)


def _settings(env: str, ack: bool) -> Settings:
    return Settings(_env_file=None, env=env, help_contacts_unverified_ack=ack)


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER]


# ===================================================================== check_help_contacts_config


def test_staging_with_flag_starts_with_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    check_help_contacts_config(_settings("staging", True), UNVERIFIED)
    recs = _records(caplog)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.levelno == logging.WARNING
    msg = rec.getMessage()
    assert "NOT verified" in msg and "АР-60" in msg and "Б-109" in msg
    # Без контактов и текстов из файла (журнал — без содержимого).
    raw = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
    for c in raw["contacts"]:
        assert c["phone"] not in msg and c["name"] not in msg and c["description"] not in msg
    assert raw["note"] not in msg


def test_staging_without_flag_refused_as_before(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with pytest.raises(ConfigError, match="АР-33"):
        check_help_contacts_config(_settings("staging", False), UNVERIFIED)
    assert _records(caplog) == []


@pytest.mark.parametrize(
    "env",
    ["production", "prod", "Staging", "STAGING", "staging ", " staging", "stage", "", "dev",
     "test", "local"],
)  # fmt: skip
@pytest.mark.parametrize("contacts", [UNVERIFIED, VERIFIED], ids=["unverified", "verified"])
def test_flag_outside_staging_refused(env: str, contacts: HelpContacts) -> None:
    """Флаг при любом env, кроме точного ``staging``, — отказ старта, даже с проверенным списком
    (флаг не должен оказаться в продуктиве незамеченным)."""
    with pytest.raises(ConfigError, match=f"{FLAG} is allowed only with FEELINGS_ENV=staging"):
        check_help_contacts_config(_settings(env, True), contacts)


@pytest.mark.parametrize("env", ["production", "prod", "Staging", "", "stage"])
def test_production_without_flag_refused_as_before(env: str) -> None:
    with pytest.raises(ConfigError, match="АР-33"):
        check_help_contacts_config(_settings(env, False), UNVERIFIED)
    check_help_contacts_config(_settings(env, False), VERIFIED)


@pytest.mark.parametrize("env", ["dev", "test", "local"])
def test_dev_envs_without_flag_unchanged(env: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    check_help_contacts_config(_settings(env, False), UNVERIFIED)
    check_help_contacts_config(_settings(env, False), VERIFIED)
    assert _records(caplog) == []


def test_staging_verified_without_flag_silent(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    check_help_contacts_config(_settings("staging", False), VERIFIED)
    assert _records(caplog) == []


def test_staging_verified_with_flag_warns_flag_not_needed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    check_help_contacts_config(_settings("staging", True), VERIFIED)
    recs = _records(caplog)
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert "not needed" in recs[0].getMessage() and "Б-109" in recs[0].getMessage()


def test_real_file_still_unverified() -> None:
    """Сам файл не тронут: пометка «не проверен» и 112 на месте (АР-33)."""
    raw = json.loads(HELP_CONTACTS_PATH.read_text(encoding="utf-8"))
    assert raw["verified_by_operator"] is False and "не проверен" in raw["note"]
    assert HELP_CONTACTS.verified_by_operator is False
    assert [c["phone"] for c in HELP_CONTACTS.contacts] == ["112"]


# ================================================================================= переменная


def test_flag_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    assert Settings(_env_file=None).help_contacts_unverified_ack is False


@pytest.mark.parametrize(
    ("raw", "want"),
    [("true", True), ("1", True), ("TRUE", True), ("false", False), ("0", False), ("", None)],
)
def test_flag_from_environment(
    monkeypatch: pytest.MonkeyPatch, raw: str, want: bool | None
) -> None:
    monkeypatch.setenv(FLAG, raw)
    if want is None:
        # Пустое значение — не «выключено молча», а ошибка настройки.
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
        return
    assert Settings(_env_file=None).help_contacts_unverified_ack is want


@pytest.mark.parametrize("raw", ["maybe", "staging", "да", "2"])
def test_flag_garbage_refused(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(FLAG, raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


# ============================================ имена в разном регистре (A8-АР60-D1, app.config)


def _clear_feelings(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.upper().startswith("FEELINGS_"):
            monkeypatch.delenv(k)


@pytest.mark.parametrize("lower_first", [True, False], ids=["lower-first", "upper-first"])
def test_upper_env_wins_over_case_twin_in_environment(
    monkeypatch: pytest.MonkeyPatch, lower_first: bool
) -> None:
    """Точное ``FEELINGS_ENV`` (его видят env-guard и скрипты) побеждает строчного двойника при
    любом порядке; флаг вне staging — отказ."""
    _clear_feelings(monkeypatch)
    pairs = [("feelings_env", "staging"), ("FEELINGS_ENV", "production")]
    for name, value in pairs if lower_first else pairs[::-1]:
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(FLAG.lower(), "true")
    s = Settings(_env_file=None)
    assert s.env == "production" and s.help_contacts_unverified_ack is True
    with pytest.raises(ConfigError, match="allowed only with FEELINGS_ENV=staging"):
        check_help_contacts_config(s, UNVERIFIED)


def test_upper_flag_wins_over_case_twin(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_feelings(monkeypatch)
    monkeypatch.setenv("FEELINGS_ENV", "staging")
    monkeypatch.setenv(FLAG.lower(), "true")
    monkeypatch.setenv(FLAG, "false")
    assert Settings(_env_file=None).help_contacts_unverified_ack is False


def test_single_lowercase_name_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без двойников — как раньше: имя без учёта регистра."""
    _clear_feelings(monkeypatch)
    monkeypatch.setenv("Feelings_Env", "staging")
    monkeypatch.setenv(FLAG.lower(), "yes")
    s = Settings(_env_file=None)
    assert s.env == "staging" and s.help_contacts_unverified_ack is True


def test_conflicting_twins_without_upper_refused_without_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Нет точного имени, а написания расходятся значением — отказ; в тексте только имена."""
    _clear_feelings(monkeypatch)
    secret = "s3cr3t-value-" + "x" * 32
    monkeypatch.setenv("feelings_session_secret", secret)
    monkeypatch.setenv("Feelings_Session_Secret", secret + "-other")
    with pytest.raises(ConfigError, match="FEELINGS_SESSION_SECRET") as exc:
        Settings(_env_file=None)
    assert secret not in str(exc.value)
    assert "Feelings_Session_Secret" in str(exc.value)


def test_equal_twins_without_upper_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_feelings(monkeypatch)
    monkeypatch.setenv("feelings_env", "staging")
    monkeypatch.setenv("Feelings_Env", "staging")
    assert Settings(_env_file=None).env == "staging"


def test_non_feelings_twins_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужие двойники (http_proxy/HTTP_PROXY) старт не ломают."""
    _clear_feelings(monkeypatch)
    monkeypatch.setenv("a2_twin_probe", "one")
    monkeypatch.setenv("A2_Twin_Probe", "two")
    assert Settings(_env_file=None).env == "production"


def test_dotenv_upper_wins_over_case_twin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """То же для ``.env``: точное имя побеждает строчное, даже если строчное ниже."""
    _clear_feelings(monkeypatch)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"FEELINGS_ENV=production\nfeelings_env=staging\n{FLAG}=true\nfeelings_session_ttl_s=77\n",
        encoding="utf-8",
    )
    s = Settings(_env_file=str(dotenv))
    assert s.env == "production" and s.session_ttl_s == 77
    with pytest.raises(ConfigError, match="allowed only with FEELINGS_ENV=staging"):
        check_help_contacts_config(s, UNVERIFIED)
    monkeypatch.chdir(tmp_path)
    assert Settings().env == "production"


def test_dotenv_conflicting_twins_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_feelings(monkeypatch)
    dotenv = tmp_path / ".env"
    dotenv.write_text("feelings_env=production\nFeelings_Env=staging\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="FEELINGS_ENV"):
        Settings(_env_file=str(dotenv))


def test_environment_beats_dotenv_and_init_beats_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Приоритет источников pydantic-settings прежний: аргументы > окружение > ``.env``; строчное
    имя в окружении по-прежнему перекрывает ``.env``."""
    _clear_feelings(monkeypatch)
    dotenv = tmp_path / ".env"
    dotenv.write_text("FEELINGS_ENV=dev\nFEELINGS_SESSION_TTL_S=11\n", encoding="utf-8")
    monkeypatch.setenv("feelings_env", "staging")
    s = Settings(_env_file=str(dotenv))
    assert (s.env, s.session_ttl_s) == ("staging", 11)
    assert Settings(_env_file=str(dotenv), env="test").env == "test"


# ================================================================================= lifespan


def _start_env(monkeypatch: pytest.MonkeyPatch, env: str, ack: str | None) -> None:
    monkeypatch.setenv("FEELINGS_ENV", env)
    if ack is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, ack)
    monkeypatch.setenv("FEELINGS_TELEGRAM_BOT_TOKEN", "123456:waiver-test-not-a-token")
    monkeypatch.setenv("FEELINGS_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("FEELINGS_BOT_USERNAME", "Waiver_test_bot")
    monkeypatch.setenv("FEELINGS_TELEGRAM_WEBHOOK_SECRET", "waiver-webhook-secret-" + "w" * 20)
    monkeypatch.setenv("FEELINGS_WEBAPP_URL", "https://waiver.example.test/")
    get_settings.cache_clear()


async def test_lifespan_staging_with_flag_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.main import lifespan

    caplog.set_level(logging.DEBUG, logger=LOGGER)
    _start_env(monkeypatch, "staging", "true")
    probe = FastAPI()
    probe.state.sessionmaker = None
    try:
        async with lifespan(probe):
            assert probe.state.sessionmaker is not None
    finally:
        get_settings.cache_clear()
    # Одно предупреждение за запуск.
    assert len([r for r in _records(caplog) if r.levelno == logging.WARNING]) == 1


@pytest.mark.parametrize(
    ("env", "ack", "match"),
    [
        ("staging", None, "АР-33"),
        ("staging", "false", "АР-33"),
        ("production", "true", "allowed only with FEELINGS_ENV=staging"),
        ("prod", "true", "allowed only with FEELINGS_ENV=staging"),
        ("production", None, "АР-33"),
    ],
)
async def test_lifespan_refused(
    monkeypatch: pytest.MonkeyPatch, env: str, ack: str | None, match: str
) -> None:
    from app.main import lifespan

    _start_env(monkeypatch, env, ack)
    probe = FastAPI()
    probe.state.sessionmaker = None
    try:
        with pytest.raises(ConfigError, match=match):
            async with lifespan(probe):
                pytest.fail("сервис запустился")
        assert probe.state.sessionmaker is None
    finally:
        get_settings.cache_clear()


# ========================================================================= ответы клиенту


@pytest.mark.parametrize(("env", "ack"), [("staging", "true"), ("test", None)])
async def test_help_contacts_response_independent_of_flag(
    monkeypatch: pytest.MonkeyPatch, env: str, ack: str | None
) -> None:
    """``GET /help`` отдаёт тот же непроверенный список (112), признак и пометку, что и без
    флага; лишних полей нет (контракт ``HelpContactList``/``HelpContact`` не меняется)."""
    from app.main import app

    _start_env(monkeypatch, env, ack)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.get("/api/v1/help")
    finally:
        get_settings.cache_clear()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    full = r.json()
    assert set(full) == {"contacts", "verified_by_operator", "unverified_note"}
    assert full["verified_by_operator"] is False
    assert full["unverified_note"] == HELP_CONTACTS.unverified_note
    body = full["contacts"]
    assert body == help_contacts()
    assert [c["phone"] for c in body] == ["112"]
    for item in body:
        assert set(item) <= {"name", "phone", "description", "round_the_clock"}


def test_crisis_contacts_source_has_no_settings_dependency() -> None:
    """Событие ``crisis`` (чат, черновики) берёт список из ``help_contacts()`` — функция без
    параметров и настроек: флаг на состав списка не влияет."""
    assert inspect.signature(help_contacts).parameters == {}
    for mod in ("chat.py", "drafts.py"):
        src = (ROOT / "backend" / "app" / "api" / mod).read_text(encoding="utf-8")
        assert "help_contacts()" in src, mod
        assert "help_contacts_unverified_ack" not in src, mod
    api_dir = ROOT / "backend" / "app"
    users = [
        p.relative_to(api_dir).as_posix()
        for p in api_dir.rglob("*.py")
        if "help_contacts_unverified_ack" in p.read_text(encoding="utf-8")
    ]
    assert sorted(users) == ["config.py", "help.py"]


# ========================================================================== шаблоны и compose


def _env_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def test_stand_templates_and_compose_do_not_carry_flag() -> None:
    """Продуктивные шаблоны и комплект стенда флаг не содержат: на стенде он до API не доходит."""
    for path in (PROD_COMPOSE, PROD_EXAMPLE, ROOT / ".env.example"):
        assert FLAG not in path.read_text(encoding="utf-8"), path
    for path in DEPLOY.glob("*.example"):
        assert FLAG not in path.read_text(encoding="utf-8"), path


def test_pc_template_enables_flag_with_reminder() -> None:
    values = _env_values(PC_EXAMPLE)
    assert values[FLAG] == "true" and values["FEELINGS_ENV"] == "staging"
    text = PC_EXAMPLE.read_text(encoding="utf-8")
    block = text[: text.index(f"{FLAG}=")]
    comment = block[block.rindex("\nFEELINGS_ENV=staging\n") :]
    assert "АР-60" in comment and "Б-109" in comment and "СНЯТЬ ДО ПРОДУКТИВА" in comment


class _Loader(yaml.SafeLoader):
    """YAML compose с тегами слияния ``!override``/``!reset`` (значение — как есть)."""


def _tag(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_Loader.add_multi_constructor("!", _tag)


def test_pc_overlay_passes_flag_only_to_api() -> None:
    data = yaml.load(PC_COMPOSE.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506
    holders = [n for n, s in data["services"].items() if FLAG in (s.get("environment") or {})]
    assert holders == ["api"]
    # По умолчанию (строки нет в .env) — выключен.
    assert data["services"]["api"]["environment"][FLAG] == f"${{{FLAG}:-false}}"


DOCKER = shutil.which("docker")


def _docker_compose_ok() -> bool:
    if DOCKER is None:
        return False
    r = subprocess.run([DOCKER, "compose", "version"], capture_output=True, text=True, check=False)
    return r.returncode == 0


def _compose_config(env_file: Path, *files: Path) -> dict[str, Any]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("FEELINGS_", "OPENROUTER", "VPS_", "TUNNEL_"))
    }
    args = [DOCKER or "docker", "compose", "--env-file", str(env_file)]
    for f in files:
        args += ["-f", str(f)]
    r = subprocess.run(
        [*args, "--profile", "ops", "config", "--format", "json"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)  # type: ignore[no-any-return]


def _filled_env(tmp: Path, template: Path, **extra: str) -> Path:
    values = {k: (v or "x" * 40) for k, v in _env_values(template).items()}
    values |= {
        "FEELINGS_DOMAIN": "203.0.113.10",
        "FEELINGS_TLS": "internal",
        "VPS_HOST": "203.0.113.10",
        "TUNNEL_KEY_DIR": str(tmp / "key"),
        "FEELINGS_SECRETS_DIR": str(tmp / "secrets"),
    } | extra
    path = tmp / ".env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


@pytest.mark.skipif(not _docker_compose_ok(), reason="нет docker compose — проверка статически")
def test_merged_compose_flag_reaches_only_pc_api(tmp_path: Path) -> None:
    pc = _compose_config(_filled_env(tmp_path, PC_EXAMPLE), PROD_COMPOSE, PC_COMPOSE)
    svcs = pc["services"]
    assert svcs["api"]["environment"][FLAG] == "true"
    assert svcs["api"]["environment"]["FEELINGS_ENV"] == "staging"
    for name, svc in svcs.items():
        if name != "api":
            assert FLAG not in (svc.get("environment") or {}), name
    # Стенд: даже если флаг вписан в .env стенда, в контейнеры он не передаётся.
    stand = _compose_config(_filled_env(tmp_path, PROD_EXAMPLE, **{FLAG: "true"}), PROD_COMPOSE)
    for name, svc in stand["services"].items():
        assert FLAG not in (svc.get("environment") or {}), name


# ============================================================================ Start-Local.ps1


def _ps_code(name: str) -> str:
    text = re.sub(r"<#.*?#>", "", (PC / name).read_text(encoding="utf-8-sig"), flags=re.S)
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def test_start_local_warns_instead_of_refusing_with_flag() -> None:
    code = _ps_code("Start-Local.ps1")
    start = code.index("$contacts = Get-Content")
    end = code.index("Invoke-Dc build")
    block = code[start:end]
    # Флаг читается с теми же истинными значениями, что у сервера.
    assert f"$cfg['{FLAG}']" in block and "^(?i:1|on|t|true|y|yes)$" in block
    # Флаг вне staging — отказ до любых действий.
    guard = block[block.index("if ($unverifiedAck -and $cfg['FEELINGS_ENV'] -cne 'staging')") :]
    assert guard.index("exit 2") < guard.index("if (-not $contacts.verified_by_operator)")
    # Непроверенный список: без флага — отказ (как раньше), с флагом — предупреждение без exit.
    unverified = block[block.index("if (-not $contacts.verified_by_operator)") :]
    no_flag = unverified[unverified.index("if (-not $unverifiedAck)") :]
    no_flag = no_flag[: no_flag.index("}")]
    assert "exit 2" in no_flag and "АР-33" in no_flag
    warn = unverified[unverified.index("}") + 1 : unverified.index("} elseif ($unverifiedAck)")]
    assert "exit" not in warn
    assert "Б-109" in warn and "АР-60" in warn and "-ForegroundColor Yellow" in warn
    # Сборка и запуск — после проверки.
    assert code.index("Invoke-Dc build") > start


# ===================================================================================== доки


def test_docs_mark_waiver() -> None:
    local = (ROOT / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    step0 = local[local.index("## 0. До начала") : local.index("## 1. BotFather")]
    assert "АР-60" in step0 and "Б-109" in step0 and FLAG in step0
    decisions = (ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
    assert any(ln.startswith("| 2026-12-02 | АР-60 |") for ln in decisions.splitlines())
    backlog = (ROOT / "docs" / "BACKLOG.md").read_text(encoding="utf-8")
    assert any(ln.startswith("| Б-109 |") for ln in backlog.splitlines())

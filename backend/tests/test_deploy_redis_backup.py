"""Ревью безопасности 5.3, наблюдения Н-11 и Н-5 (A7): пароль Redis и шифрование копий.

ТЗ §9.1 (защита данных), §10 (резервные копии); docs/DEPLOY.md §3, §10; docs/LOCAL.md.

Проверяется:
- Redis стенда (и ПК — тот же compose): пароль из ``FEELINGS_REDIS_PASSWORD`` (обязателен,
  ``:?``), только у redis и api; в аргументах процесса пароля нет (``requirepass`` — в файле на
  tmpfs); проверка живости — с паролем. Настоящим ``redis-server`` (если есть в PATH) по той же
  команде, что в compose: без пароля — NOAUTH, с паролем — работает, в /proc/…/cmdline и environ
  процесса пароля нет; счётчик лимита приложения (``RedisDailyLimit``) работает по URL, который
  собирает compose; пустой пароль — код 64;
- ``gen_secrets.py``: пароль Redis создаётся, в старый .env без строки — дописывается, повторный
  запуск ничего не меняет, ключи шифрования так не дописываются, значения не печатаются;
- ``backup.sh`` с ``FEELINGS_BACKUP_AGE_RECIPIENTS``: копия ``.dump.age`` (600), открытого дампа
  не остаётся, расшифровка ключом даёт читаемый архив; закрытый ключ в файле получателей, нет
  файла или нет age — отказ до pg_dump; срок хранения действует и на ``.dump.age``;
- ``restore-check.sh`` с зашифрованной копией: с ключом — проверка проходит, без ключа или с чужим
  — отказ, временная база удалена;
- ``Backup-Local.ps1`` (pwsh в среде нет) — по тексту.

Ключи age создаются во временном каталоге теста (age-keygen); данные выдуманные, сеть не нужна."""

# ruff: noqa: S603, S607, S108
# Фиксированные команды теста (sh, redis-server, redis-cli, age, pg_restore) с аргументами из
# теста; /tmp — путь внутри контейнера в тексте команды compose, в тесте он подменяется.

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import socket
import stat
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from app.core.limits import RedisDailyLimit
from tests import test_deploy_a8 as _a8
from tests.test_deploy_a8 import (
    BACKUP,
    GEN,
    Cluster,
    OwnerEnv,
    _dump,
    _good_source,
    _restore_dbs,
    _run,
)

# Фикстуры test_deploy_a8: временные базы тестового кластера, прослойка docker, владелец для
# restore-check.sh (роли кластера общие — CLAUDE.md).
cluster = _a8.cluster
shim = _a8.shim
source_db = _a8.source_db
owner_env = _a8.owner_env

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "deploy"
COMPOSE_FILE = DEPLOY / "docker-compose.prod.yml"
PC = ROOT / "infra" / "tunnel" / "pc"
EXAMPLES = (DEPLOY / ".env.prod.example", PC / ".env.pc.example")
VAR = "FEELINGS_REDIS_PASSWORD"
REDIS_SERVER = shutil.which("redis-server")
REDIS_CLI = shutil.which("redis-cli")
AGE = shutil.which("age")
AGE_KEYGEN = shutil.which("age-keygen")
DOCKER = shutil.which("docker")
needs_redis = pytest.mark.skipif(
    REDIS_SERVER is None or REDIS_CLI is None, reason="нет redis-server/redis-cli"
)
needs_age = pytest.mark.skipif(AGE is None or AGE_KEYGEN is None, reason="нет age/age-keygen")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def _unescape(value: str) -> str:
    """Как compose: «$$» в значении — литерал «$» для оболочки контейнера."""
    return value.replace("$$", "$")


# =========================================================================== Redis: статически


def test_redis_password_required_and_only_redis_and_api(compose: dict) -> None:
    raw = COMPOSE_FILE.read_text(encoding="utf-8")
    uses = re.findall(r"\$\{" + VAR + r"(:[?-][^}]*)?\}", raw)
    assert uses and all(u.startswith(":?") for u in uses), uses
    svcs = compose["services"]
    users = {n for n, s in svcs.items() if VAR in yaml.safe_dump(s.get("environment") or {})}
    assert users == {"redis", "api"}
    assert svcs["redis"]["environment"]["REDIS_PASSWORD"].startswith("${" + VAR + ":?")
    url = svcs["api"]["environment"]["FEELINGS_REDIS_URL"]
    assert re.fullmatch(r"redis://:\$\{" + VAR + r":\?[^}]*\}@redis:6379/0", url), url
    # Других путей к Redis без пароля нет: URL Redis есть только у api.
    for name, svc in svcs.items():
        env = svc.get("environment") or {}
        if name != "api":
            assert "FEELINGS_REDIS_URL" not in env, name


def test_redis_password_not_in_process_arguments(compose: dict) -> None:
    redis = compose["services"]["redis"]
    cmd = redis["command"]
    assert cmd[:2] == ["/bin/sh", "-c"] and len(cmd) == 3
    script = _unescape(cmd[2])
    assert "--requirepass" not in script
    # Пароль — в файл настроек на tmpfs, затем штатная точка входа образа (понижение прав).
    assert "printf 'requirepass %s\\n' \"$REDIS_PASSWORD\" > /tmp/redis.conf" in script
    assert "umask 077" in script and script.index("umask 077") < script.index("printf")
    assert "unset REDIS_PASSWORD" in script
    assert re.search(
        r"exec /usr/local/bin/docker-entrypoint\.sh redis-server /tmp/redis\.conf "
        r"--save '' --appendonly no$",
        script,
    ), script
    assert redis["tmpfs"] == ["/tmp"]
    hc = redis["healthcheck"]["test"]
    assert hc[0] == "CMD-SHELL" and "REDISCLI_AUTH=" in hc[1] and "-a " not in hc[1]
    assert redis["networks"] == ["data"] and not redis.get("ports")


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_templates_have_empty_redis_password(path: Path) -> None:
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith(VAR)]
    assert lines == [f"{VAR}="], lines


# =========================================================================== Redis: настоящий сервер


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def redis_cmd(tmp_path: Path, compose: dict) -> tuple[str, Path, Path, int]:
    """Команда сервиса redis из compose — для запуска здесь: точка входа образа и chown —
    заглушки (права в тесте не понижаются), /tmp/redis.conf — во временном каталоге, порт —
    свободный на 127.0.0.1. Остальной текст — без изменений."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker-entrypoint.sh").write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
    (bindir / "chown").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for f in bindir.iterdir():
        f.chmod(0o755)
    conf = tmp_path / "redis.conf"
    port = _free_port()
    script = _unescape(compose["services"]["redis"]["command"][2])
    for old, new in (
        ("/usr/local/bin/docker-entrypoint.sh", str(bindir / "docker-entrypoint.sh")),
        ("/tmp/redis.conf", str(conf)),
        ("--appendonly no", f"--appendonly no --port {port} --bind 127.0.0.1 --dir {tmp_path}"),
    ):
        assert old in script, old
        script = script.replace(old, new)
    return script, bindir, conf, port


def _healthcheck(compose: dict, port: int, password: str) -> int:
    test = _unescape(compose["services"]["redis"]["healthcheck"]["test"][1])
    test = test.replace("redis-cli", f"redis-cli -p {port}")
    env = {"PATH": os.environ["PATH"], "REDIS_PASSWORD": password}
    return subprocess.run(["sh", "-c", test], env=env, capture_output=True, check=False).returncode


@contextlib.contextmanager
def _redis(script: str, bindir: Path, password: str, port: int) -> Iterator[subprocess.Popen[str]]:
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "REDIS_PASSWORD": password}
    proc = subprocess.Popen(["sh", "-c", script], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)  # fmt: skip
    try:
        deadline = time.monotonic() + 15
        while True:
            if proc.poll() is not None:
                pytest.fail(f"redis завершился: {proc.stderr.read() if proc.stderr else ''}")
            with socket.socket() as s:
                s.settimeout(0.2)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert time.monotonic() < deadline, "redis не слушает"
            time.sleep(0.1)
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@needs_redis
def test_redis_requires_password_and_hides_it(
    redis_cmd: tuple[str, Path, Path, int], compose: dict
) -> None:
    script, bindir, conf, port = redis_cmd
    password = "a7FakeRedisPw_" + uuid.uuid4().hex  # выдуманный, формат token_urlsafe
    with _redis(script, bindir, password, port) as proc:
        assert stat.S_IMODE(conf.stat().st_mode) == 0o600
        cli = [REDIS_CLI or "redis-cli", "-p", str(port)]
        r = subprocess.run([*cli, "ping"], capture_output=True, text=True, check=False)
        assert "NOAUTH" in r.stdout + r.stderr
        assert _healthcheck(compose, port, password) == 0
        assert _healthcheck(compose, port, "wrong-" + password) != 0
        # exec: процесс redis — тот же PID, что у оболочки; пароля нет ни в аргументах, ни в
        # окружении процесса.
        cmdline = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
        environ = Path(f"/proc/{proc.pid}/environ").read_bytes()
        assert b"redis-server" in cmdline
        assert password.encode() not in cmdline and password.encode() not in environ
        assert b"REDIS_PASSWORD=" not in environ

        # Приложение — по URL, как его собирает compose для api.
        url = compose["services"]["api"]["environment"]["FEELINGS_REDIS_URL"]
        url = re.sub(r"\$\{" + VAR + r":\?[^}]*\}", password, url).replace(
            "@redis:6379", f"@127.0.0.1:{port}"
        )

        async def use() -> tuple[bool, int]:
            limit = RedisDailyLimit.from_url(url)
            try:
                d = await limit.acquire(uuid.uuid4(), 5, force=False)
                return d.allowed, d.count
            finally:
                await limit.aclose()

        assert asyncio.run(use()) == (True, 1)
        bad = url.replace(password, "wrong-" + password)

        async def use_bad() -> None:
            limit = RedisDailyLimit.from_url(bad)
            try:
                await limit.acquire(uuid.uuid4(), 5, force=False)
            finally:
                await limit.aclose()

        with pytest.raises(Exception, match=r"(?i)auth|password|WRONGPASS"):
            asyncio.run(use_bad())


@pytest.mark.parametrize("password", [None, ""])
def test_redis_refuses_empty_password(
    redis_cmd: tuple[str, Path, Path, int], password: str | None
) -> None:
    script, bindir, conf, _port = redis_cmd
    env = {"PATH": f"{bindir}:{os.environ['PATH']}"}
    if password is not None:
        env["REDIS_PASSWORD"] = password
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True,
                       check=False, timeout=30)  # fmt: skip
    assert r.returncode == 64, r.stderr
    assert "FEELINGS_REDIS_PASSWORD" in r.stderr
    assert not conf.exists()


# =========================================================================== gen_secrets.py


def _gen(tmp: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["python3", "-I", str(GEN), "--dir", str(tmp), *args],
                          capture_output=True, text=True, check=False)  # fmt: skip


def _values(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_gen_secrets_fills_redis_password(tmp_path: Path, example: Path) -> None:
    r = _gen(tmp_path, "--example", str(example))
    assert r.returncode == 1  # ручные переменные не заданы
    pw = _values(tmp_path / ".env")[VAR]
    assert re.fullmatch(r"[A-Za-z0-9_-]{40,}", pw), (
        "пароль — token_urlsafe(32), без кодирования в URL"
    )
    assert f"заполнено: {VAR}" in r.stdout and pw not in r.stdout + r.stderr
    before = (tmp_path / ".env").read_text(encoding="utf-8")
    r2 = _gen(tmp_path, "--example", str(example))
    assert (tmp_path / ".env").read_text(encoding="utf-8") == before
    assert VAR not in r2.stdout


def test_gen_secrets_appends_redis_password_to_old_env(tmp_path: Path) -> None:
    """Старый .env (до ревью 5.3) без строки пароля Redis: строка дописывается один раз, прочие
    значения не меняются; пропавшие ключи шифрования так НЕ создаются."""
    assert _gen(tmp_path).returncode == 1
    env = tmp_path / ".env"
    old = [ln for ln in env.read_text(encoding="utf-8").splitlines()
           if not ln.startswith((VAR, "FEELINGS_ENCRYPTION_KEYS="))]  # fmt: skip
    env.write_text("\n".join(old) + "\n", encoding="utf-8")
    before = _values(env)
    r = _gen(tmp_path)
    after = _values(env)
    assert f"заполнено: {VAR}" in r.stdout
    assert re.fullmatch(r"[A-Za-z0-9_-]{40,}", after.pop(VAR))
    assert after == before
    assert "FEELINGS_ENCRYPTION_KEYS" not in after
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    text = env.read_text(encoding="utf-8")
    r2 = _gen(tmp_path)
    assert env.read_text(encoding="utf-8") == text and VAR not in r2.stdout
    assert text.count(f"\n{VAR}=") == 1


@pytest.mark.skipif(DOCKER is None, reason="нет docker CLI")
def test_compose_refuses_without_redis_password(tmp_path: Path) -> None:
    """``docker compose config`` (демон не нужен): без пароля Redis — отказ с именем переменной."""
    _gen(tmp_path)
    env_file = tmp_path / ".env"
    text = env_file.read_text(encoding="utf-8")
    manual = {
        "FEELINGS_DOMAIN": "localhost",
        "FEELINGS_TLS": "internal",
        "FEELINGS_TELEGRAM_BOT_TOKEN": "123456789:AAFakeA7TokenForStaticCheck_xxxxxxxxxx",
        "FEELINGS_BOT_USERNAME": "a7_fake_bot",
        "OPENROUTER_API_KEY": "sk-or-a7-fake",
        "FEELINGS_SECRETS_DIR": str(tmp_path / "secrets"),
    }
    for k, v in manual.items():
        text, n = re.subn(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
        if not n:
            text += f"{k}={v}\n"
    env_file.write_text(text, encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if not k.startswith(("FEELINGS_", "OPENROUTER"))}

    def config(path: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [DOCKER or "docker", "compose", "-p", "a7static", "-f", str(COMPOSE_FILE),
             "--env-file", str(path), "--profile", "ops", "config", "--quiet"],
            env=base, capture_output=True, text=True, check=False,
        )  # fmt: skip

    ok = config(env_file)
    assert ok.returncode == 0, ok.stderr
    broken = tmp_path / "broken.env"
    broken.write_text(re.sub(rf"^{VAR}=.*$", f"{VAR}=", text, flags=re.M), encoding="utf-8")
    r = config(broken)
    assert r.returncode != 0 and VAR in r.stderr


# =========================================================================== backup.sh + age


@pytest.fixture
def age_keys(tmp_path: Path) -> tuple[Path, Path]:
    """Пара ключей age для теста: закрытый — identity, открытый — файл получателей."""
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    identity = keys / "identity.txt"
    subprocess.run([AGE_KEYGEN or "age-keygen", "-o", str(identity)], check=True,
                   capture_output=True)  # fmt: skip
    pub = subprocess.run([AGE_KEYGEN or "age-keygen", "-y", str(identity)], check=True,
                         capture_output=True, text=True).stdout  # fmt: skip
    recipients = keys / "recipients.txt"
    recipients.write_text(f"# получатель копий стенда (тест)\n{pub}", encoding="utf-8")
    return identity, recipients


def _files(d: Path) -> list[Path]:
    return sorted(p for p in d.iterdir() if p.is_file() and p.name != ".backup.lock")


@needs_age
def test_backup_encrypted_copy(
    shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path]
) -> None:
    identity, recipients = age_keys
    env = shim | {"A8_DB": source_db, "FEELINGS_BACKUP_AGE_RECIPIENTS": str(recipients)}
    r = _run(BACKUP, env)
    assert r.returncode == 0, r.stderr
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    files = _files(bdir)
    assert len(files) == 1, files
    copy = files[0]
    assert re.fullmatch(r"feelings-\d{4}-\d\d-\d\d-\d{6}-\d{9}\.dump\.age", copy.name)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    raw = copy.read_bytes()
    assert raw.startswith(b"age-encryption.org/v1")
    assert "выдуманный".encode() not in raw and b"a8_rows" not in raw
    plain = subprocess.run([AGE or "age", "-d", "-i", str(identity), str(copy)],
                           capture_output=True, check=True).stdout  # fmt: skip
    listing = subprocess.run(["pg_restore", "--list"], input=plain, capture_output=True,
                             check=True).stdout  # fmt: skip
    assert b"a8_rows" in listing
    assert "выдуманный" not in r.stdout + r.stderr


@needs_age
@pytest.mark.parametrize("case", ["secret_key_in_file", "missing_file", "empty_file", "no_age"])
def test_backup_encryption_refusals_before_dump(
    tmp_path: Path, shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path], case: str
) -> None:
    identity, recipients = age_keys
    env = shim | {"A8_DB": source_db}
    code = 64
    if case == "secret_key_in_file":
        env["FEELINGS_BACKUP_AGE_RECIPIENTS"] = str(identity)
    elif case == "missing_file":
        env["FEELINGS_BACKUP_AGE_RECIPIENTS"] = str(tmp_path / "нет.txt")
    elif case == "empty_file":
        empty = tmp_path / "empty.txt"
        empty.write_text("", encoding="utf-8")
        env["FEELINGS_BACKUP_AGE_RECIPIENTS"] = str(empty)
    else:
        # PATH без age: только то, что backup.sh нужно до проверки (dirname, grep).
        only = tmp_path / "only"
        only.mkdir()
        for tool in ("dirname", "grep"):
            (only / tool).symlink_to(shutil.which(tool) or f"/usr/bin/{tool}")
        env["PATH"] = str(only)
        env["FEELINGS_BACKUP_AGE_RECIPIENTS"] = str(recipients)
        code = 69
    r = subprocess.run(["/bin/bash", str(BACKUP)], env=env, capture_output=True, text=True,
                       check=False, timeout=60)  # fmt: skip
    assert r.returncode == code, (case, r.stderr)
    assert not Path(env["A8_SHIM_LOG"]).exists()  # pg_dump даже не запускался
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    assert not bdir.exists() or _files(bdir) == []
    assert "AGE-SECRET-KEY" not in r.stdout + r.stderr


@needs_age
def test_backup_encrypted_failure_leaves_nothing(
    shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path]
) -> None:
    _identity, recipients = age_keys
    env = shim | {"A8_DB": source_db, "A8_SHIM_MODE": "garbage_dump",
                  "FEELINGS_BACKUP_AGE_RECIPIENTS": str(recipients)}  # fmt: skip
    r = _run(BACKUP, env)
    assert r.returncode != 0
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    assert _files(bdir) == []


@needs_age
def test_backup_retention_covers_encrypted_copies(
    shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path]
) -> None:
    _identity, recipients = age_keys
    env = shim | {"A8_DB": source_db, "FEELINGS_BACKUP_AGE_RECIPIENTS": str(recipients)}
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    bdir.mkdir(mode=0o700)
    for name, days in (("feelings-old.dump.age", 31), ("feelings-new.dump.age", 1),
                       ("feelings-old-plain.dump", 31), ("other.dump.age", 45)):  # fmt: skip
        p = bdir / name
        p.write_bytes(b"old")
        t = time.time() - days * 86400
        os.utime(p, (t, t))
    r = _run(BACKUP, env)
    assert r.returncode == 0, r.stderr
    names = {p.name for p in bdir.iterdir()}
    assert "feelings-old.dump.age" not in names and "feelings-old-plain.dump" not in names
    assert {"feelings-new.dump.age", "other.dump.age"} <= names


# =========================================================================== restore-check.sh + age


@needs_age
def test_restore_check_encrypted_copy(
    tmp_path: Path, owner_env: OwnerEnv, cluster: Cluster, age_keys: tuple[Path, Path]
) -> None:
    identity, recipients = age_keys
    before = _restore_dbs(cluster)
    plain = _dump(cluster, _good_source(cluster, owner_env.role), tmp_path / "good.dump")
    enc = Path(owner_env.env["FEELINGS_BACKUP_DIR"])
    enc.mkdir(mode=0o700, exist_ok=True)
    copy = enc / "feelings-2026-12-02-000000-000000000.dump.age"
    subprocess.run([AGE or "age", "-R", str(recipients), "-o", str(copy), str(plain)], check=True)
    plain.unlink()

    # Без ключа — отказ до восстановления.
    r = _run(owner_env.script, owner_env.env)
    assert r.returncode == 64, r.stdout + r.stderr
    assert "FEELINGS_BACKUP_AGE_IDENTITY" in r.stderr
    assert _restore_dbs(cluster) == before

    # Чужой ключ — отказ, временная база удалена.
    other = tmp_path / "other.txt"
    subprocess.run([AGE_KEYGEN or "age-keygen", "-o", str(other)], check=True, capture_output=True)
    r = _run(owner_env.script, owner_env.env | {"FEELINGS_BACKUP_AGE_IDENTITY": str(other)})
    assert r.returncode != 0
    assert _restore_dbs(cluster) == before

    # Свой ключ — самая свежая копия (по умолчанию) восстанавливается и проверяется.
    r = _run(owner_env.script, owner_env.env | {"FEELINGS_BACKUP_AGE_IDENTITY": str(identity)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "users: 1" in r.stdout and "схема: 0013" in r.stdout
    assert "Анна" not in r.stdout + r.stderr
    assert _restore_dbs(cluster) == before


# =========================================================================== Backup-Local.ps1 (текст)


def test_backup_local_ps1_optional_age_encryption() -> None:
    raw = (PC / "Backup-Local.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    code = "\n".join(ln for ln in text.split("#>", 1)[1].splitlines()
                     if not ln.lstrip().startswith("#"))  # fmt: skip
    assert "[string]$AgeRecipients = $env:FEELINGS_BACKUP_AGE_RECIPIENTS" in code
    # Закрытый ключ в файле получателей — отказ до pg_dump.
    refuse = code.index("'AGE-SECRET-KEY-'")
    assert refuse < code.index("pg_dump")
    assert "& age -R $AgeRecipients" in code
    # Открытый дамп удаляется в finally — и при успехе, и при сбое шифрования.
    fin = code.index("finally", code.index("& age -R"))
    assert "Remove-Item -LiteralPath $plain" in code[fin : fin + 200]
    assert "'feelings-*.dump.age'" in code

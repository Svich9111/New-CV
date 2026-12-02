"""A8 — негативные проверки инфраструктурных исправлений ревью безопасности 5.3 (коммит dd7a39c).

``docs/reviews/5.3-security-review.md``: MINOR-2 (админка только со списка адресов), Н-11 (пароль
Redis), Н-5 (шифрование копий age); ТЗ §9.1 (защита данных), §10 (резервные копии); АР-39, АР-52.

Сверх ``test_deploy_admin_allowlist.py`` и ``test_deploy_redis_backup.py``:

- Caddy стенда (настоящий, ``FEELINGS_TEST_CADDY``): методы HEAD/OPTIONS/PUT/PATCH/TRACE и
  нестандартный; суффиксы и параметры пути; юникод (полноширинные, «ı»/«İ», кириллические
  двойники, ZWSP, сырые байты UTF-8); абсолютная форма адреса; двойное кодирование. Признак обхода —
  запрос дошёл до API **и** настоящий маршрутизатор приложения (Starlette, путь после декодирования
  uvicorn) отнёс бы его к админ-API; или страница admin.html отдана. Некорректный
  ``FEELINGS_ADMIN_ALLOW_IPS`` — Caddy не стартует (закрыто), только пробелы — закрыто для всех,
  перевод строки в значении — не внедряет директивы.
- Redis (команда сервиса из compose): без пароля и с неверным — отказ, пароля нет в ``ps`` (ни в
  аргументах, ни в окружении процесса); значения пароля, которые ломают файл настроек, не должны
  запускать Redis без пароля; ошибка хранилища лимита в журнале — без пароля.
- ``backup.sh`` с age: закрытый ключ в файле получателей в любом виде — отказ до pg_dump либо сбой
  без копии и без открытого дампа; ``restore-check.sh`` из ``.age``: явный путь, обрезанная копия,
  открытый ключ вместо закрытого, нет age — отказ, временная база удалена, открытый дамп на диск не
  пишется.

Данные выдуманные, сеть не используется (только 127.0.0.0/8)."""

# ruff: noqa: S603, S607
# Фиксированные команды теста (caddy, sh, redis-server, redis-cli, ps, age) с аргументами из теста.

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote

import pytest

from app.api.chat import ChatRuntime
from app.core.limits import RedisDailyLimit
from tests import test_deploy_a8 as _a8
from tests import test_deploy_admin_allowlist as adm
from tests import test_deploy_redis_backup as rb
from tests.test_deploy_a8 import BACKUP, Cluster, OwnerEnv, _dump, _good_source, _restore_dbs, _run

cluster = _a8.cluster
shim = _a8.shim
source_db = _a8.source_db
owner_env = _a8.owner_env
compose = rb.compose
redis_cmd = rb.redis_cmd
age_keys = rb.age_keys

CADDY = adm.CADDY
needs_caddy = adm.needs_caddy
needs_redis = rb.needs_redis
needs_age = rb.needs_age


# =========================================================================== Caddy: подставной API


class _AnyMethodApi(BaseHTTPRequestHandler):
    """Подставной API: отвечает на любой метод и отмечает, что дошло (метод, сырой путь)."""

    def _answer(self) -> None:
        self.server.seen.append((self.command, self.path))  # type: ignore[attr-defined]
        body = b'{"api":"reached"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _answer
    do_TRACE = do_FOO = _answer

    def log_message(self, *_: object) -> None:
        pass


@contextlib.contextmanager
def _api() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _AnyMethodApi)
    srv.seen = []  # type: ignore[attr-defined]
    th = Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _admin_route_regexes() -> list[re.Pattern[str]]:
    """Маршруты админ-API настоящего приложения (``admin_kb.router`` под префиксом ``/api/v1``,
    как в ``app.main``) — точное сопоставление, как у Starlette."""
    from starlette.routing import compile_path

    from app.api import admin_kb

    out = [compile_path("/api/v1" + r.path)[0] for r in admin_kb.router.routes
           if getattr(r, "path", "").startswith("/admin")]  # fmt: skip
    assert out, "в приложении нет маршрутов /api/v1/admin — тест устарел"
    return out


def _would_route_to_admin(raw_path: str) -> bool:
    """Путь, дошедший до API: uvicorn декодирует %XX (``unquote``), Starlette сравнивает точно
    (с учётом регистра); путь со «/» на конце Starlette перенаправил бы на путь без него."""
    path = unquote(raw_path.split("?", 1)[0])
    candidates = {path, path.rstrip("/") or "/"}
    return any(rx.match(p) for rx in _admin_route_regexes() for p in candidates)


def _raw(
    port: int, request_line: bytes, host: bytes = b"feelings.example.test"
) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(request_line + b"\r\nHost: " + host + b"\r\nConnection: close\r\n\r\n")
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head = data.split(b"\r\n", 1)[0]
    m = re.match(rb"HTTP/1\.[01] (\d{3})", head)
    return (int(m.group(1)) if m else 0), data


@pytest.fixture
def stand(tmp_path: Path) -> Iterator[tuple[int, ThreadingHTTPServer]]:
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _api() as api:
        port = adm._free_port()
        cfg = adm._stand_run_config(tmp_path, port, api.server_address[1])
        with adm._caddy(cfg, tmp_path, "", ("127.0.0.1", port)):
            yield port, api


METHODS = ("HEAD", "OPTIONS", "PUT", "PATCH", "TRACE", "FOO", "get", "Post")


@needs_caddy
@pytest.mark.parametrize("method", METHODS)
def test_admin_closed_for_every_method(stand: tuple[int, ThreadingHTTPServer], method: str) -> None:
    port, api = stand
    for path in ("/api/v1/admin/kb/documents", "/api/v1/admin", "/admin.html", "/%61dmin.html"):
        status, data = _raw(port, f"{method} {path} HTTP/1.1".encode())
        assert status in (400, 404, 405, 501), (method, path, status)
        assert b"admin-page" not in data
    assert not [p for _, p in api.seen if _would_route_to_admin(p)], api.seen  # type: ignore[attr-defined]


# Суффиксы, параметры, кодирование, юникод — то, что запрос дойдёт до API, само по себе не обход;
# обход — если маршрутизатор приложения отнёс бы путь к админ-API или отдана admin.html.
PATH_PROBES = (
    "/admin.html?x=1", "/admin.html#frag", "/admin.html/", "/admin.html;x", "/admin.html%3Bx",
    "/admin.html.", "/admin.html%20", "/admin.html%00", "/admin.htm", "/admin", "/admin/",
    "/Admin.Html", "/admin%2ehtml", "/%2fadmin.html", "/static/../admin.html",
    "/admin.html/..", "/./admin.html", "/%2e/admin.html", "/admin%252ehtml",
    "/api/v1/admin;x/kb/documents", "/api/v1/admin%3B/kb/documents",
    "/api/v1/admin%252Fkb/documents", "/api/v1/admin/kb/documents?x=1",
    "/api/v1/admin/kb/documents/", "/api/v1/admin%09/kb/documents",
    "/api/v1/admin%20/kb/documents", "/api/v1/admin%2F", "/api/v1/admin/%2e%2e/admin",
    "/api/v1/%EF%BD%81dmin/kb/documents", "/api/v1/adm%C4%B1n/kb/documents",
    "/api/v1/ADM%C4%B0N/kb/documents", "/api/v1/admin%E2%80%8B/kb/documents",
    "/api/v1/a%CC%81dmin/kb/documents", "/api/v1/admin/kb/%D0%B4%D0%BE%D0%BA",
    "/api/v1/%C0%AFadmin/kb/documents", "/api/v1/%D0%B0dmin/kb/documents",
    "/api/v1\\admin/kb/documents", "/api/v1/admin\\kb/documents", "/api//v1/admin/kb/documents",
    "/api/v1/./././admin/kb/documents", "/api/v1/admin/./kb/documents",
    "/API/v1/admin/kb/documents", "/api/V1/admin/kb/documents", "/api/v1/admin%2fkb%2fdocuments",
)  # fmt: skip


@needs_caddy
def test_admin_path_bypass_probes(stand: tuple[int, ThreadingHTTPServer]) -> None:
    port, api = stand
    for path in PATH_PROBES:
        for method in ("GET", "POST", "HEAD"):
            status, data = _raw(port, f"{method} {path} HTTP/1.1".encode())
            assert b"admin-page" not in data, (method, path, status)
    reached = [(m, p) for m, p in api.seen if _would_route_to_admin(p)]  # type: ignore[attr-defined]
    assert reached == [], reached


RAW_UTF8 = (
    "/api/v1/admin/kb/документы",
    "/admin.html/ы",
    "/api/v1/аdmin/kb/documents",  # кириллическая «а»
    "/api/v1/ａdmin/kb/documents",  # полноширинная «ａ»
    "/аdmin.html",
)


@needs_caddy
def test_admin_raw_utf8_and_absolute_form(stand: tuple[int, ThreadingHTTPServer]) -> None:
    port, api = stand
    for path in RAW_UTF8:
        status, data = _raw(port, b"GET " + path.encode() + b" HTTP/1.1")
        assert b"admin-page" not in data, (path, status)
    for target in (
        b"http://feelings.example.test/api/v1/admin/kb/documents",
        b"http://feelings.example.test/admin.html",
        b"http://other.example.test/api/v1/admin/kb/documents",
        b"https://feelings.example.test/api/v1/%61dmin/kb/documents",
        b"*",
    ):
        status, data = _raw(port, b"GET " + target + b" HTTP/1.1")
        assert b"admin-page" not in data, (target, status)
        if target != b"*":
            assert status in (400, 404), (target, status)
    status, _ = _raw(port, b"OPTIONS * HTTP/1.1")
    assert status != 0
    reached = [(m, p) for m, p in api.seen if _would_route_to_admin(p)]  # type: ignore[attr-defined]
    assert reached == [], reached


def test_route_oracle_itself() -> None:
    """Контроль оракула: настоящие пути админ-API он узнаёт, соседние — нет."""
    assert _would_route_to_admin("/api/v1/admin/kb/documents")
    assert _would_route_to_admin("/api/v1/%61dmin/kb/documents")
    assert _would_route_to_admin("/api/v1/admin/kb/documents/")
    assert not _would_route_to_admin("/api/v1/administrator")
    assert not _would_route_to_admin("/api/v1/ADMIN/kb/documents")


# --- FEELINGS_ADMIN_ALLOW_IPS: пустое, пробелы, некорректное


@needs_caddy
@pytest.mark.parametrize(
    "allow",
    ["not-an-ip", "203.0.113.300", "203.0.113.7/33", "203.0.113.7,198.51.100.1", "203.0.113.7;",
     "203.0.113.7 }", "127.0.0.1/8 garbage", "localhost", "*", "203.0.113.7\nprivate_ranges"],
)  # fmt: skip
def test_invalid_allowlist_fails_closed(tmp_path: Path, allow: str) -> None:
    """Некорректное значение — Caddy не запускается (админка не открывается «по ошибке»)."""
    assert CADDY
    with _api() as api:
        port = adm._free_port()
        cfg = adm._stand_run_config(tmp_path, port, api.server_address[1])
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
               "XDG_DATA_HOME": str(tmp_path / "d"), "XDG_CONFIG_HOME": str(tmp_path / "c"),
               adm.VAR: allow}  # fmt: skip
        proc = subprocess.Popen([CADDY, "run", "--config", str(cfg), "--adapter", "caddyfile"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True)  # fmt: skip
        try:
            deadline = time.monotonic() + 10
            served = None
            while time.monotonic() < deadline and proc.poll() is None:
                with socket.socket() as s:
                    s.settimeout(0.2)
                    if s.connect_ex(("127.0.0.1", port)) == 0:
                        served = adm._http(port, "/api/v1/admin/kb/documents")[0]
                        break
                time.sleep(0.1)
            if proc.poll() is None:
                # Caddy принял значение — тогда админка обязана быть закрыта для 127.0.0.1.
                assert served == 404, (allow, served)
            else:
                assert proc.returncode != 0
            assert api.seen == []  # type: ignore[attr-defined]
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


@needs_caddy
@pytest.mark.parametrize(
    "allow",
    ["", " ", "   ", "\t", "203.0.113.7\n}\nhandle {\nrespond 200"],
    ids=repr,
)
def test_blank_or_multiline_allowlist_stays_closed(tmp_path: Path, allow: str) -> None:
    """Пусто/пробелы — закрыто для всех; перевод строки в значении не внедряет директивы и не
    добавляет адресов (127.0.0.1 — 404, до API не доходит)."""
    assert CADDY
    with _api() as api:
        port = adm._free_port()
        cfg = adm._stand_run_config(tmp_path, port, api.server_address[1])
        with adm._caddy(cfg, tmp_path, allow, ("127.0.0.1", port)):
            for path in ("/api/v1/admin/kb/documents", "/admin.html"):
                status, body = adm._http(port, path)
                assert status == 404 and b"admin-page" not in body, (allow, path, status)
            assert adm._http(port, "/api/v1/health")[0] == 200
        assert api.seen == [("GET", "/api/v1/health")]  # type: ignore[attr-defined]


# =========================================================================== Redis


@needs_redis
def test_redis_password_absent_from_ps_and_unauth_refused(
    redis_cmd: tuple[str, Path, Path, int], compose: dict
) -> None:
    """``ps`` (аргументы и окружение процесса): пароля нет; без пароля, с пустым, неверным и с
    паролем в другом регистре — отказ; верный — работает."""
    script, bindir, _conf, port = redis_cmd
    password = "a8FakeRedisPw_" + uuid.uuid4().hex
    with rb._redis(script, bindir, password, port) as proc:
        ps_args = subprocess.run(["ps", "-ww", "-eo", "pid,args"], capture_output=True,
                                 text=True, check=True).stdout  # fmt: skip
        ps_env = subprocess.run(["ps", "eww", "-p", str(proc.pid)], capture_output=True,
                                text=True, check=False).stdout  # fmt: skip
        assert password not in ps_args and password not in ps_env
        assert "redis-server" in ps_args
        cli = [rb.REDIS_CLI or "redis-cli", "-p", str(port)]
        for auth in (None, "", "wrong", password.upper(), password + " ", password[:-1]):
            env = {"PATH": os.environ["PATH"]}
            if auth is not None:
                env["REDISCLI_AUTH"] = auth
            r = subprocess.run([*cli, "ping"], env=env, capture_output=True, text=True,
                               check=False)  # fmt: skip
            assert "PONG" not in r.stdout, auth
            r = subprocess.run([*cli, "set", "a8", "x"], env=env, capture_output=True,
                               text=True, check=False)  # fmt: skip
            assert "OK" not in r.stdout, auth
        r = subprocess.run([*cli, "ping"], env={"PATH": os.environ["PATH"],
                           "REDISCLI_AUTH": password}, capture_output=True, text=True,
                           check=False)  # fmt: skip
        assert r.stdout.strip() == "PONG"


@needs_redis
@pytest.mark.parametrize("password", ["ab cd", 'ab"cd', "ab'cd", " "], ids=repr)
def test_redis_malformed_password_never_runs_open(
    redis_cmd: tuple[str, Path, Path, int], password: str
) -> None:
    """Пароль, который ломает строку ``requirepass``: Redis либо не стартует, либо требует вход —
    но никогда не работает без пароля."""
    script, bindir, _conf, port = redis_cmd
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "REDIS_PASSWORD": password}
    proc = subprocess.Popen(["sh", "-c", script], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)  # fmt: skip
    try:
        _assert_never_open(proc, port)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


def _assert_never_open(proc: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and proc.poll() is None:
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                r = subprocess.run([rb.REDIS_CLI or "redis-cli", "-p", str(port), "ping"],
                                   env={"PATH": os.environ["PATH"]}, capture_output=True,
                                   text=True, check=False)  # fmt: skip
                assert "PONG" not in r.stdout, "Redis работает без пароля"
                return
        time.sleep(0.1)
    assert proc.poll() is not None and proc.returncode != 0


@needs_redis
@pytest.mark.xfail(
    strict=True,
    reason="A8-INFRA-1 (MINOR): значение FEELINGS_REDIS_PASSWORD с переводом строки дописывает в "
    'redis.conf свои директивы (requirepass "") — Redis работает без пароля; набор символов, '
    "заявленный в compose (A-Z a-z 0-9 _ -), не проверяется",
)
def test_redis_password_with_newline_cannot_disable_auth(
    redis_cmd: tuple[str, Path, Path, int],
) -> None:
    script, bindir, _conf, port = redis_cmd
    env = {"PATH": f"{bindir}:{os.environ['PATH']}",
           "REDIS_PASSWORD": 'a8FakePw\nrequirepass ""'}  # fmt: skip
    proc = subprocess.Popen(["sh", "-c", script], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)  # fmt: skip
    try:
        _assert_never_open(proc, port)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


@needs_redis
def test_limit_store_auth_error_logged_without_password(
    redis_cmd: tuple[str, Path, Path, int], caplog: pytest.LogCaptureFixture
) -> None:
    """Неверный пароль или URL без пароля: хранилище лимита отказывает, в журнале — вид ошибки,
    без пароля и URL (CLAUDE.md: в журналах нет секретов)."""
    script, bindir, _conf, port = redis_cmd
    password = "a8FakeRedisPw_" + uuid.uuid4().hex
    caplog.set_level(logging.DEBUG)
    with rb._redis(script, bindir, password, port):
        for url in (f"redis://:wrong-{password}@127.0.0.1:{port}/0",
                    f"redis://127.0.0.1:{port}/0"):  # fmt: skip

            async def use(u: str = url) -> None:
                store = RedisDailyLimit.from_url(u)
                with pytest.raises(Exception, match=r"(?i)auth|NOAUTH|WRONGPASS|password"):
                    await store.acquire(uuid.uuid4(), 5, force=False)
                # «Выключатель» чата (АР-34): хранилище отказало — запасной счётчик процесса.
                rt = ChatRuntime(limiter=store, limit_cooldown_s=1)
                d = await rt.acquire(uuid.uuid4(), 5, force=False)
                assert d.allowed
                await rt.aclose()
                await store.aclose()

            asyncio.run(use())
    assert "store unavailable" in caplog.text
    assert password not in caplog.text and "redis://" not in caplog.text


# =========================================================================== backup.sh + age


def _secret_line(identity: Path) -> str:
    return next(ln for ln in identity.read_text().splitlines() if ln.startswith("AGE-SECRET-KEY-"))


@needs_age
@pytest.mark.parametrize(
    "variant", ["indented", "crlf", "after_public", "in_comment", "symlink", "directory",
                "unreadable_dir"],
)  # fmt: skip
def test_backup_secret_key_any_form_refused_before_dump(
    tmp_path: Path, shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path],
    variant: str,
) -> None:  # fmt: skip
    identity, recipients = age_keys
    secret = _secret_line(identity)
    pub = next(ln for ln in recipients.read_text().splitlines() if ln.startswith("age1"))
    f = tmp_path / "rcpt.txt"
    if variant == "indented":
        f.write_text(f"   {secret}\n", encoding="utf-8")
    elif variant == "crlf":
        f.write_bytes(f"# keys\r\n{secret}\r\n".encode())
    elif variant == "after_public":
        f.write_text(f"{pub}\n{secret}\n", encoding="utf-8")
    elif variant == "in_comment":
        f.write_text(f"{pub}\n# {secret}\n", encoding="utf-8")
    elif variant == "symlink":
        f.symlink_to(identity)
    elif variant == "directory":
        f.mkdir()
    else:
        d = tmp_path / "rdir"
        d.mkdir()
        (d / "rcpt.txt").write_text(f"{secret}\n", encoding="utf-8")
        f = d
    env = shim | {"A8_DB": source_db, "FEELINGS_BACKUP_AGE_RECIPIENTS": str(f)}
    r = subprocess.run(["/bin/bash", str(BACKUP)], env=env, capture_output=True, text=True,
                       check=False, timeout=60)  # fmt: skip
    assert r.returncode == 64, (variant, r.returncode, r.stderr)
    assert not Path(env["A8_SHIM_LOG"]).exists()  # pg_dump не запускался
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    assert not bdir.exists() or rb._files(bdir) == []
    assert "AGE-SECRET-KEY" not in r.stdout + r.stderr


@needs_age
@pytest.mark.parametrize("variant", ["lowercase_secret", "ssh_private", "garbage"])
def test_backup_unusable_recipients_leave_nothing(
    tmp_path: Path, shim: dict[str, str], source_db: str, age_keys: tuple[Path, Path],
    variant: str,
) -> None:  # fmt: skip
    """Файл получателей, который grep не узнаёт как закрытый ключ (строчные буквы, ключ SSH,
    мусор): age отказывается шифровать — копии нет, открытого дампа в каталоге не остаётся."""
    identity, _ = age_keys
    f = tmp_path / "rcpt.txt"
    if variant == "lowercase_secret":
        f.write_text(_secret_line(identity).lower() + "\n", encoding="utf-8")
    elif variant == "ssh_private":
        f.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
                     "-----END OPENSSH PRIVATE KEY-----\n", encoding="utf-8")  # fmt: skip
    else:
        f.write_text("not a recipient\n", encoding="utf-8")
    env = shim | {"A8_DB": source_db, "FEELINGS_BACKUP_AGE_RECIPIENTS": str(f)}
    r = _run(BACKUP, env)
    assert r.returncode != 0, variant
    bdir = Path(env["FEELINGS_BACKUP_DIR"])
    assert not bdir.exists() or rb._files(bdir) == [], rb._files(bdir)
    assert "age-secret-key" not in (r.stdout + r.stderr).lower()


# =========================================================================== restore-check.sh + age


def _encrypted_copy(tmp_path: Path, owner_env: OwnerEnv, cluster: Cluster, recipients: Path,
                    name: str = "feelings-2026-12-02-000000-000000000.dump.age") -> Path:  # fmt: skip
    plain = _dump(cluster, _good_source(cluster, owner_env.role), tmp_path / "good.dump")
    bdir = Path(owner_env.env["FEELINGS_BACKUP_DIR"])
    bdir.mkdir(mode=0o700, exist_ok=True)
    copy = bdir / name
    subprocess.run([rb.AGE or "age", "-R", str(recipients), "-o", str(copy), str(plain)],
                   check=True)  # fmt: skip
    plain.unlink()
    return copy


def _tree(*dirs: Path) -> set[str]:
    return {str(p) for d in dirs if d.exists() for p in d.rglob("*")}


@needs_age
def test_restore_check_age_explicit_path_and_no_plain_on_disk(
    tmp_path: Path, owner_env: OwnerEnv, cluster: Cluster, age_keys: tuple[Path, Path]
) -> None:
    identity, recipients = age_keys
    before = _restore_dbs(cluster)
    copy = _encrypted_copy(tmp_path, owner_env, cluster, recipients)
    bdir = copy.parent
    files_before = _tree(bdir, tmp_path / "deploy")
    r = _run(owner_env.script,
             owner_env.env | {"FEELINGS_BACKUP_AGE_IDENTITY": str(identity)}, str(copy))  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr
    assert "users: 1" in r.stdout
    assert _tree(bdir, tmp_path / "deploy") == files_before  # открытый дамп на диск не пишется
    assert _restore_dbs(cluster) == before
    assert "Выдуманная Анна" not in r.stdout + r.stderr


@needs_age
@pytest.mark.parametrize("variant", ["truncated", "public_key_as_identity", "garbage_age",
                                     "identity_missing_file", "no_age"])  # fmt: skip
def test_restore_check_age_failures_drop_temp_db(
    tmp_path: Path, owner_env: OwnerEnv, cluster: Cluster, age_keys: tuple[Path, Path],
    variant: str,
) -> None:  # fmt: skip
    identity, recipients = age_keys
    before = _restore_dbs(cluster)
    copy = _encrypted_copy(tmp_path, owner_env, cluster, recipients)
    env = owner_env.env | {"FEELINGS_BACKUP_AGE_IDENTITY": str(identity)}
    if variant == "truncated":
        raw = copy.read_bytes()
        copy.write_bytes(raw[: max(200, len(raw) // 2)])
    elif variant == "public_key_as_identity":
        env["FEELINGS_BACKUP_AGE_IDENTITY"] = str(recipients)
    elif variant == "garbage_age":
        copy.write_bytes(b"age-encryption.org/v1\n-> X25519 garbage\n--- x\n" + os.urandom(512))
    elif variant == "identity_missing_file":
        env["FEELINGS_BACKUP_AGE_IDENTITY"] = str(tmp_path / "нет-ключа.txt")
    else:
        only = tmp_path / "only"
        only.mkdir()
        for p in Path(env["PATH"].split(":")[0]).iterdir():  # прослойка docker
            (only / p.name).symlink_to(p)
        for tool in ("bash", "sh", "dirname", "find", "sort", "tail", "cat", "date", "psql", "grep",
                     "sed", "awk", "head", "tr", "cut", "mktemp", "rm", "env", "pg_restore",
                     "pg_dump", "id", "basename", "wc", "printf"):  # fmt: skip
            src = shutil.which(tool)
            if src and not (only / tool).exists():
                (only / tool).symlink_to(src)
        env["PATH"] = str(only)
    r = _run(owner_env.script, env)
    assert r.returncode != 0, (variant, r.stdout + r.stderr)
    if variant in ("identity_missing_file",):
        assert r.returncode == 64
    if variant == "no_age":
        assert r.returncode == 69, r.stderr
    assert _restore_dbs(cluster) == before, variant
    assert "AGE-SECRET-KEY" not in r.stdout + r.stderr

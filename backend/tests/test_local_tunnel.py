"""Запуск на ПК оператора с выходом в сеть через обратный SSH-туннель на VPS (docs/LOCAL.md).

Статические проверки набора ``infra/tunnel/`` в духе ``test_deploy_a8.py`` — без Docker-демона,
без сети и без VPS:

- дополнение compose для ПК: Caddy опубликован только на 127.0.0.1, у туннеля нет портов и нет
  доступа к сети БД, ключ — каталог вне репозитория только для чтения; ``docker compose config``
  (если есть CLI) — объединённый комплект: порты только у Caddy и только на 127.0.0.1, отказ без
  каждой переменной туннеля, файл-секрет суперпользователя — в ``infra/tunnel/pc/secrets``;
- туннель (настоящий ``sh`` и подставной ``ssh``): обратный порт только на 127.0.0.1 VPS, строгая
  проверка ключа сервера по known_hosts, ExitOnForwardFailure, ServerAlive*; без ключа — код 78;
- ``caddy-http.sh``: Caddyfile стенда — ровно три правки (доверие заголовкам от туннеля, адрес
  ``:8080``, без ``tls``), иначе отказ; с настоящим Caddy API получает ``X-Forwarded-Proto: https``
  от VPS, а переадресация FastAPI за uvicorn ``--proxy-headers`` ведёт на ``https://``;
- VPS: строка authorized_keys (restrict, permitlisten), блок sshd Match, Caddyfile проксирует
  только на loopback, issuer acme с профилем shortlived, журнал ошибок отфильтрован; шаблон
  ``infra/tunnel/vps/Caddyfile`` — тот же текст, что в docs/VPS_TUNNEL_SETUP.md (без переменных
  окружения); с ``bind`` Caddy (и переадресация HTTP→HTTPS) не слушает все адреса;
- ``Start-Local.ps1``: миграции только по ``-Migrate``, с подтверждением и резервной копией;
- шаблон ``.env`` для ПК без значений секретов и в ``.gitignore``; ``gen_secrets.py --example``;
- в файлах набора нет токенов, приватных ключей и настоящих IP (только 203.0.113.0/24 и др.
  документационные диапазоны и 127.0.0.1).

Данные выдуманные."""

# ruff: noqa: S603, S607, S108
# Фиксированные команды теста (sh, git, docker, python3, caddy) с аргументами из теста.

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "deploy"
TUNNEL = ROOT / "infra" / "tunnel"
PC = TUNNEL / "pc"
VPS = TUNNEL / "vps"
PROD_COMPOSE = DEPLOY / "docker-compose.prod.yml"
PC_COMPOSE = PC / "docker-compose.tunnel.yml"
PC_EXAMPLE = PC / ".env.pc.example"
PROD_EXAMPLE = DEPLOY / ".env.prod.example"
ENTRYPOINT = PC / "tunnel-entrypoint.sh"
CADDY_HTTP = PC / "caddy-http.sh"
GEN = DEPLOY / "gen_secrets.py"
DOCKER = shutil.which("docker")
# caddy: FEELINGS_TEST_CADDY или PATH; в CI обязателен (FEELINGS_TEST_REQUIRE_CADDY=1).
CADDY = os.environ.get("FEELINGS_TEST_CADDY") or shutil.which("caddy")
REQUIRE_CADDY = bool(os.environ.get("FEELINGS_TEST_REQUIRE_CADDY"))
# Без caddy — пропуск, кроме CI: там отсутствие бинарника — падение, а не тихий пропуск.
needs_caddy = pytest.mark.skipif(
    CADDY is None and not REQUIRE_CADDY, reason="нет caddy — проверка только статически"
)
DOC_VPS = ROOT / "docs" / "VPS_TUNNEL_SETUP.md"
DOC_LOCAL = ROOT / "docs" / "LOCAL.md"
TUNNEL_PORT = "18080"

SECRET_VARS = (
    "FEELINGS_OWNER_DB_PASSWORD",
    "FEELINGS_API_DB_PASSWORD",
    "FEELINGS_WORKER_DB_PASSWORD",
    "FEELINGS_ADMIN_DB_PASSWORD",
    "FEELINGS_TELEGRAM_BOT_TOKEN",
    "FEELINGS_TELEGRAM_WEBHOOK_SECRET",
    "FEELINGS_SESSION_SECRET",
    "FEELINGS_ENCRYPTION_KEYS",
    "FEELINGS_MEMORY_FINGERPRINT_KEY",
    "OPENROUTER_API_KEY",
    "FEELINGS_ADMIN_TOKEN_SHA256",
)
# То, что оператор вписывает в .env ПК сам (выдуманные значения для тестов).
MANUAL = {
    "FEELINGS_DOMAIN": "203.0.113.10",
    "VPS_HOST": "203.0.113.10",
    "FEELINGS_TELEGRAM_BOT_TOKEN": "123456:test-not-a-token",
    "FEELINGS_BOT_USERNAME": "feelings_test_bot",
    "OPENROUTER_API_KEY": "test-not-a-key",
}


def _env_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def _code(text: str, comment: str = "#") -> str:
    """Текст без комментариев (до конца строки)."""
    return "\n".join(line.split(comment, 1)[0] for line in text.splitlines())


# ================================================================================ compose для ПК


class _ComposeLoader(yaml.SafeLoader):
    """YAML compose с тегами слияния ``!override``/``!reset`` (значение — как есть)."""


def _compose_tag(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_ComposeLoader.add_multi_constructor("!", _compose_tag)


@pytest.fixture(scope="module")
def pc_compose() -> dict[str, Any]:
    data = yaml.load(PC_COMPOSE.read_text(encoding="utf-8"), Loader=_ComposeLoader)  # noqa: S506
    return cast(dict[str, Any], data)


def test_pc_caddy_only_loopback_port(pc_compose: dict[str, Any]) -> None:
    """Входящих портов у ПК нет: Caddy — только 127.0.0.1:8080 (проверка с самого ПК), 80/443
    стенда сняты (``!override``), TLS — на VPS."""
    raw = PC_COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+ports: !override\s*$", raw, re.M)
    caddy = pc_compose["services"]["caddy"]
    assert caddy["ports"] == ["127.0.0.1:8080:8080"]
    for name, svc in pc_compose["services"].items():
        for port in svc.get("ports") or []:
            assert str(port).startswith("127.0.0.1:"), (name, port)
        assert svc.get("network_mode") != "host", name
        assert "expose" not in svc, name


def test_pc_caddy_reuses_stand_caddyfile_over_http(pc_compose: dict[str, Any]) -> None:
    caddy = pc_compose["services"]["caddy"]
    assert "build" not in caddy and "image" not in caddy  # образ стенда (caddy.Dockerfile)
    assert caddy["entrypoint"] == ["/bin/sh", "/opt/feelings/caddy-http.sh"]
    assert caddy["command"][:2] == ["/etc/caddy/Caddyfile", "/tmp/Caddyfile.http"]
    assert caddy["command"][2:] == [
        "caddy", "run", "--config", "/tmp/Caddyfile.http", "--adapter", "caddyfile",
    ]  # fmt: skip
    assert caddy["volumes"] == ["../tunnel/pc/caddy-http.sh:/opt/feelings/caddy-http.sh:ro"]


def test_pc_tunnel_service_hardened(pc_compose: dict[str, Any]) -> None:
    t = pc_compose["services"]["tunnel"]
    assert "ports" not in t and "expose" not in t
    assert t["restart"] == "unless-stopped"
    assert t["read_only"] is True and t["cap_drop"] == ["ALL"]
    assert t["security_opt"] == ["no-new-privileges:true"]
    assert t["tmpfs"] == ["/tmp"]
    # Только сеть Caddy (edge); к БД и Redis (data, internal) доступа нет.
    assert t["networks"] == ["edge"]
    assert t["environment"]["TUNNEL_TARGET"] == "caddy:8080"
    assert t["environment"]["VPS_HOST"].startswith("${VPS_HOST:?")
    # Ключ — каталог вне репозитория, обязателен, только чтение.
    assert len(t["volumes"]) == 1
    vol = t["volumes"][0]
    assert vol.startswith("${TUNNEL_KEY_DIR:?") and vol.endswith(":/run/tunnel:ro")
    assert t["depends_on"] == {"caddy": {"condition": "service_healthy"}}
    assert pc_compose["name"] == "feelings-pc"


def test_pc_compose_only_caddy_and_tunnel_changed(pc_compose: dict[str, Any]) -> None:
    """Дополнение не ослабляет комплект стенда: остальные сервисы (env-guard, read_only, сеть
    data) приходят из docker-compose.prod.yml без изменений."""
    assert set(pc_compose["services"]) == {"caddy", "tunnel", "api"}
    assert set(pc_compose) == {"name", "services"}
    # api — только одна переменная временного отступления АР-60 (Б-109), больше ничего: точка
    # входа, read_only, сети и прочие переменные — из комплекта стенда.
    assert pc_compose["services"]["api"] == {
        "environment": {
            "FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK": "${FEELINGS_HELP_CONTACTS_UNVERIFIED_ACK:-false}"
        }
    }


# ------------------------------------------------------------------ docker compose config (CLI)


def _pc_env(tmp: Path, **extra: str) -> Path:
    r = subprocess.run(
        ["python3", "-I", str(GEN), "--dir", str(tmp), "--example", str(PC_EXAMPLE)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode in (0, 1), r.stderr
    env = tmp / ".env"
    text = env.read_text(encoding="utf-8")
    values = MANUAL | {"TUNNEL_KEY_DIR": str(tmp / "key")} | extra
    for k, v in values.items():
        text, n = re.subn(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
        if not n:
            text += f"{k}={v}\n"
    env.write_text(text, encoding="utf-8")
    return env


def _config(env_file: Path) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("FEELINGS_", "OPENROUTER", "VPS_", "TUNNEL_"))
    }
    return subprocess.run(
        [DOCKER or "docker", "compose", "--env-file", str(env_file), "-f", str(PROD_COMPOSE),
         "-f", str(PC_COMPOSE), "--profile", "ops", "config", "--format", "json"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip


@pytest.mark.skipif(DOCKER is None, reason="нет docker CLI — проверка только статически")
def test_merged_compose_ports_only_loopback_caddy(tmp_path: Path) -> None:
    import json

    r = _config(_pc_env(tmp_path))
    assert r.returncode == 0, r.stderr
    cfg = json.loads(r.stdout)
    assert cfg["name"] == "feelings-pc"
    published = {n: s["ports"] for n, s in cfg["services"].items() if s.get("ports")}
    assert set(published) == {"caddy"}
    assert published["caddy"] == [
        {"mode": "ingress", "host_ip": "127.0.0.1", "target": 8080, "published": "8080",
         "protocol": "tcp"}
    ]  # fmt: skip
    svcs = cfg["services"]
    for name in ("postgres", "redis"):
        assert svcs[name]["networks"] == {"data": None}, name
    assert set(svcs["tunnel"]["networks"]) == {"edge"}
    assert cfg["networks"]["data"]["internal"] is True
    # Сервисы приложения — с точкой входа стенда (только staging/production).
    guard = svcs["api"]["entrypoint"]
    for name in (
        "api",
        "worker-memory",
        "worker-kb",
        "worker-pipeline",
        "worker-notify",
        "migrate",
    ):
        assert svcs[name]["entrypoint"] == guard, name
        assert svcs[name]["read_only"] is True, name
    assert svcs["api"]["environment"]["FEELINGS_ENV"] == "staging"
    assert svcs["api"]["environment"]["FEELINGS_WEBAPP_URL"] == "https://203.0.113.10/"
    assert svcs["worker-notify"]["environment"]["FEELINGS_WEBAPP_URL"] == "https://203.0.113.10/"
    # Файл-секрет суперпользователя — рядом с .env ПК (относительно infra/deploy по шаблону).
    secret = Path(cfg["secrets"]["postgres_superuser_password"]["file"])
    assert secret == PC / "secrets" / "postgres_superuser_password"
    # Скрипт Caddy и контекст сборки туннеля — из репозитория.
    binds = [v for v in svcs["caddy"]["volumes"] if v["type"] == "bind"]
    assert [Path(v["source"]) for v in binds] == [CADDY_HTTP]
    assert Path(svcs["tunnel"]["build"]["context"]) == PC
    assert Path(svcs["caddy"]["build"]["context"]) == ROOT


@pytest.mark.skipif(DOCKER is None, reason="нет docker CLI — проверка только статически")
@pytest.mark.parametrize("var", ["VPS_HOST", "TUNNEL_KEY_DIR", "FEELINGS_DOMAIN"])
def test_merged_compose_refuses_without_tunnel_variable(tmp_path: Path, var: str) -> None:
    r = _config(_pc_env(tmp_path, **{var: ""}))
    assert r.returncode != 0
    assert var in r.stderr


# ===================================================================================== туннель


@pytest.fixture
def fake_ssh(tmp_path: Path) -> dict[str, str]:
    """Подставной ``ssh`` в PATH: записывает аргументы и права копии ключа."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_SSH_ARGS"\n'
        'stat -c %a "$TMPDIR/id_ed25519" > "$FAKE_SSH_ARGS.mode"\n',
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "id_ed25519").write_text("not a real key\n", encoding="utf-8")
    (keys / "id_ed25519").chmod(0o644)
    (keys / "known_hosts").write_text(
        "203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE\n", encoding="utf-8"
    )
    work = tmp_path / "work"
    work.mkdir()
    return {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "TMPDIR": str(work),
        "TUNNEL_KEY_MOUNT": str(keys),
        "FAKE_SSH_ARGS": str(tmp_path / "args"),
        "VPS_HOST": "203.0.113.10",
        "VPS_SSH_PORT": "2222",
        "TUNNEL_USER": "feelings-tunnel",
        "TUNNEL_REMOTE_PORT": TUNNEL_PORT,
        "TUNNEL_TARGET": "caddy:8080",
    }


def _run_entry(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(ENTRYPOINT)], env=env, capture_output=True, text=True, check=False
    )


def test_tunnel_ssh_arguments(fake_ssh: dict[str, str]) -> None:
    r = _run_entry(fake_ssh)
    assert r.returncode == 0, r.stderr
    args = Path(fake_ssh["FAKE_SSH_ARGS"]).read_text(encoding="utf-8").splitlines()
    opts = {args[i + 1] for i, a in enumerate(args) if a == "-o"}
    assert "StrictHostKeyChecking=yes" in opts
    assert f"UserKnownHostsFile={fake_ssh['TUNNEL_KEY_MOUNT']}/known_hosts" in opts
    assert "GlobalKnownHostsFile=/dev/null" in opts
    assert "ExitOnForwardFailure=yes" in opts
    assert "ServerAliveInterval=15" in opts and "ServerAliveCountMax=3" in opts
    assert {"BatchMode=yes", "IdentitiesOnly=yes", "ForwardAgent=no", "ForwardX11=no"} <= opts
    # Обратный порт — только на 127.0.0.1 VPS; ни -L, ни -D, ни -g.
    forwards = [args[i + 1] for i, a in enumerate(args) if a == "-R"]
    assert forwards == [f"127.0.0.1:{TUNNEL_PORT}:caddy:8080"]
    assert not {"-L", "-D", "-g", "-A", "-X", "-Y"} & set(args)
    assert {"-N", "-T"} <= set(args)
    assert args[args.index("-p") + 1] == "2222"
    assert args[-2:] == ["--", "feelings-tunnel@203.0.113.10"]
    # Ключ — копия с правами 600 во временном каталоге (tmpfs контейнера), не исходный файл.
    assert args[args.index("-i") + 1] == f"{fake_ssh['TMPDIR']}/id_ed25519"
    assert Path(fake_ssh["FAKE_SSH_ARGS"] + ".mode").read_text().strip() == "600"


@pytest.mark.parametrize("missing", ["id_ed25519", "known_hosts"])
def test_tunnel_refuses_without_key_or_known_hosts(fake_ssh: dict[str, str], missing: str) -> None:
    (Path(fake_ssh["TUNNEL_KEY_MOUNT"]) / missing).unlink()
    r = _run_entry(fake_ssh)
    assert r.returncode == 78
    assert missing in r.stderr
    assert not Path(fake_ssh["FAKE_SSH_ARGS"]).exists()


def test_tunnel_refuses_without_vps_host(fake_ssh: dict[str, str]) -> None:
    env = {k: v for k, v in fake_ssh.items() if k != "VPS_HOST"}
    r = _run_entry(env)
    assert r.returncode != 0 and "VPS_HOST" in r.stderr


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("VPS_SSH_PORT", "0"),
        ("VPS_SSH_PORT", "65536"),
        ("VPS_SSH_PORT", "123456"),
        ("VPS_SSH_PORT", "22 -g"),
        ("TUNNEL_REMOTE_PORT", "0.0.0.0:18080"),
        ("TUNNEL_REMOTE_PORT", "18080:0.0.0.0"),
        ("VPS_HOST", "-oProxyCommand=id"),
        ("VPS_HOST", "203.0.113.10 -g"),
        ("VPS_HOST", "   "),
        ("TUNNEL_USER", "-oGatewayPorts=yes"),
        ("TUNNEL_USER", "root@203.0.113.11"),
        ("TUNNEL_TARGET", "postgres:5432 -g"),
        ("TUNNEL_TARGET", "caddy:"),
    ],
)
def test_tunnel_refuses_malformed_values(fake_ssh: dict[str, str], var: str, value: str) -> None:
    """Наблюдение A8 Н-1: формат значений проверяется до ssh — код 78, имя переменной в
    сообщении, ssh не запускается, копии ключа нет."""
    fake_ssh[var] = value
    r = _run_entry(fake_ssh)
    assert r.returncode == 78, r.stderr
    assert var in r.stderr
    assert not Path(fake_ssh["FAKE_SSH_ARGS"]).exists()
    assert not (Path(fake_ssh["TMPDIR"]) / "id_ed25519").exists()


@pytest.mark.parametrize("value", ["2001:db8::10", "vps.example.org"])
def test_tunnel_accepts_ipv6_and_hostname(fake_ssh: dict[str, str], value: str) -> None:
    fake_ssh["VPS_HOST"] = value
    r = _run_entry(fake_ssh)
    assert r.returncode == 0, r.stderr
    args = Path(fake_ssh["FAKE_SSH_ARGS"]).read_text(encoding="utf-8").splitlines()
    assert args[-2:] == ["--", f"feelings-tunnel@{value}"]


@pytest.mark.parametrize(
    "content", ["# только комментарий\n", "\n\n", "  # отступ\n\n", "203.0.113.10\n"]
)
def test_tunnel_refuses_known_hosts_without_key_line(
    fake_ssh: dict[str, str], content: str
) -> None:
    """Наблюдение A8 Н-2: known_hosts без строки ключа — понятный отказ точки входа (78), а не
    сообщение ssh."""
    (Path(fake_ssh["TUNNEL_KEY_MOUNT"]) / "known_hosts").write_text(content, encoding="utf-8")
    r = _run_entry(fake_ssh)
    assert r.returncode == 78
    assert "known_hosts нет строки ключа" in r.stderr
    assert not Path(fake_ssh["FAKE_SSH_ARGS"]).exists()


def test_tunnel_accepts_bracketed_known_hosts_with_crlf(fake_ssh: dict[str, str]) -> None:
    (Path(fake_ssh["TUNNEL_KEY_MOUNT"]) / "known_hosts").write_bytes(
        b"# keyscan\r\n[203.0.113.10]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE\r\n"
    )
    assert _run_entry(fake_ssh).returncode == 0


def test_tunnel_never_disables_host_key_checking() -> None:
    """Ни в одном файле набора проверка ключа VPS не отключается."""
    bad = re.compile(
        r"StrictHostKeyChecking[= ]+(no|off|accept-new)|UserKnownHostsFile[= ]+/dev/null"
        r"|GatewayPorts[= ]+(yes|clientspecified)",
        re.I,
    )
    for path in TUNNEL.rglob("*"):
        if path.is_file():
            assert not bad.search(path.read_text(encoding="utf-8-sig")), path
    assert not bad.search((ROOT / "docs" / "LOCAL.md").read_text(encoding="utf-8"))


def test_tunnel_image_minimal_context() -> None:
    dockerfile = (PC / "tunnel.Dockerfile").read_text(encoding="utf-8")
    code = _code(dockerfile)
    assert re.search(r"^USER tunnel$", code, re.M)
    assert re.findall(r"^COPY .*$", code, re.M) == [
        "COPY tunnel-entrypoint.sh /usr/local/bin/tunnel-entrypoint.sh"
    ]
    ignore = (PC / "tunnel.Dockerfile.dockerignore").read_text(encoding="utf-8")
    assert [ln for ln in _code(ignore).split() if ln] == ["*", "!tunnel-entrypoint.sh"]


# ================================================================================ Caddy на ПК


def _caddy_http(src: Path, dst: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(CADDY_HTTP), str(src), str(dst)], capture_output=True, text=True, check=False
    )


TRUSTED = ["\tservers {", "\t\ttrusted_proxies static private_ranges", "\t}"]


def test_caddy_http_changes_exactly_three_places(tmp_path: Path) -> None:
    prod = (DEPLOY / "Caddyfile").read_text(encoding="utf-8").splitlines()
    r = _caddy_http(DEPLOY / "Caddyfile", tmp_path / "out")
    assert r.returncode == 0, r.stderr
    out = (tmp_path / "out").read_text(encoding="utf-8").splitlines()
    g = prod.index("{")
    i = prod.index("{$FEELINGS_DOMAIN} {")
    assert g < i
    expected = [
        *prod[: g + 1],
        *TRUSTED,
        *prod[g + 1 : i],
        "http://:8080 {",
        *[ln for ln in prod[i + 1 :] if ln != "\ttls {$FEELINGS_TLS}"],
    ]
    assert out == expected
    assert not re.search(r"^\s*tls(\s|$)", "\n".join(out), re.M)
    # Заголовки безопасности, пределы и фильтр журнала стенда — на месте.
    text = "\n".join(out)
    for needle in ("Content-Security-Policy", "request>uri delete", "request>headers delete",
                   "max_size 17MiB", "reverse_proxy api:8000"):  # fmt: skip
        assert needle in text, needle


def test_caddy_http_accepts_crlf_checkout(tmp_path: Path) -> None:
    crlf = tmp_path / "Caddyfile"
    crlf.write_bytes((DEPLOY / "Caddyfile").read_bytes().replace(b"\n", b"\r\n"))
    assert _caddy_http(crlf, tmp_path / "a").returncode == 0
    assert _caddy_http(DEPLOY / "Caddyfile", tmp_path / "b").returncode == 0
    assert (tmp_path / "a").read_bytes() == (tmp_path / "b").read_bytes()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.replace("{$FEELINGS_DOMAIN} {", "example.org {"),
        lambda s: s.replace("\ttls {$FEELINGS_TLS}\n", ""),
        lambda s: s + "\n{$FEELINGS_DOMAIN} {\n\ttls {$FEELINGS_TLS}\n}\n",
        lambda s: s.replace("\n{\n", "\n{ # общий блок\n", 1),  # нет строки «{»
        lambda s: s + "\n{\n}\n",  # строка «{» дважды
    ],
)
def test_caddy_http_refuses_changed_stand_caddyfile(tmp_path: Path, mutate) -> None:  # type: ignore[no-untyped-def]
    src = tmp_path / "Caddyfile"
    src.write_text(mutate((DEPLOY / "Caddyfile").read_text(encoding="utf-8")), encoding="utf-8")
    r = _caddy_http(src, tmp_path / "out")
    assert r.returncode == 78
    assert "caddy-http.sh" in r.stderr


# ------------------------------------------------- X-Forwarded-Proto: VPS → туннель → Caddy ПК → API


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _EchoHeaders(BaseHTTPRequestHandler):
    """Подставной API: отвечает заголовками запроса, которые до него дошли."""

    def do_GET(self) -> None:
        body = json.dumps({k.lower(): v for k, v in self.headers.items()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


@contextlib.contextmanager
def _caddy_run(config: Path, home: Path, *addrs: tuple[str, int]) -> Iterator[None]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CONFIG_HOME": str(home / "config"),
    }
    proc = subprocess.Popen(
        [CADDY or "caddy", "run", "--config", str(config), "--adapter", "caddyfile"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 20
        pending = set(addrs)
        while pending:
            if proc.poll() is not None:
                pytest.fail(f"caddy завершился: {proc.stderr.read() if proc.stderr else ''}")
            assert time.monotonic() < deadline, f"caddy не слушает {pending}"
            for addr in list(pending):
                with socket.socket() as s:
                    s.settimeout(0.2)
                    if s.connect_ex(addr) == 0:
                        pending.discard(addr)
            time.sleep(0.1)
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _upstream_headers(tmp_path: Path, caddyfile: str) -> dict[str, str]:
    """Caddyfile ПК с подставным API на 127.0.0.1; запрос — как его шлёт Caddy VPS через туннель
    (``X-Forwarded-Proto: https``, адрес клиента в ``X-Forwarded-For``). Возвращает заголовки,
    которые получил API."""
    tmp_path.mkdir()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHeaders)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = _free_port()
        # Адрес сайта без имени хоста, как у ПК (запрос приходит с Host VPS); слушает только 127.0.0.1.
        text = caddyfile.replace("http://:8080 {", f"http://:{port} {{\n\tbind 127.0.0.1")
        text = text.replace("api:8000", f"127.0.0.1:{srv.server_address[1]}")
        text = text.replace("\n{\n", "\n{\n\tadmin off\n", 1)
        assert f"http://:{port} {{" in text and "api:8000" not in text
        cfg = tmp_path / "Caddyfile.run"
        cfg.write_text(text, encoding="utf-8")
        with _caddy_run(cfg, tmp_path, ("127.0.0.1", port)):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/echo",
                headers={
                    "Host": "203.0.113.10",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "198.51.100.7",
                },
            )
            with opener.open(req, timeout=10) as resp:
                return cast(dict[str, str], json.loads(resp.read()))
    finally:
        srv.shutdown()
        srv.server_close()


@needs_caddy
def test_pc_caddy_passes_forwarded_proto_from_tunnel(tmp_path: Path) -> None:
    """Ревью A6 MINOR-6: Caddy ПК доверяет X-Forwarded-* от туннеля (Caddy VPS ставит их сам), и
    API видит схему https. Контроль: без правки ``trusted_proxies`` тот же Caddy передал бы
    ``http`` — правка действительно нужна."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    out = tmp_path / "Caddyfile.http"
    assert _caddy_http(DEPLOY / "Caddyfile", out).returncode == 0
    pc = out.read_text(encoding="utf-8")
    got = _upstream_headers(tmp_path / "a", pc)
    assert got["x-forwarded-proto"] == "https"
    assert got["x-forwarded-for"].split(",")[0].strip() == "198.51.100.7"
    untrusted = pc.replace("\n".join(TRUSTED) + "\n", "", 1)
    assert untrusted != pc
    assert _upstream_headers(tmp_path / "b", untrusted)["x-forwarded-proto"] == "http"


async def test_api_redirect_follows_forwarded_proto() -> None:
    """Вторая половина цепочки: uvicorn стенда (``--proxy-headers``, ``--forwarded-allow-ips=*``)
    берёт схему из X-Forwarded-Proto, и автоматическая переадресация FastAPI (лишний «/») ведёт на
    ``https://``, а не на ``http://<адрес>/…``, который Mini App не откроет."""
    import httpx
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from app.main import app

    api = yaml.safe_load(PROD_COMPOSE.read_text(encoding="utf-8"))["services"]["api"]["command"]
    assert "--proxy-headers" in api and "--forwarded-allow-ips=*" in api
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts="*")  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=wrapped, client=("172.18.0.3", 41000))  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://203.0.113.10") as c:
        r = await c.get("/api/v1/health/", headers={"X-Forwarded-Proto": "https"})
        plain = await c.get("/api/v1/health/")
    assert r.status_code == 307
    assert r.headers["location"] == "https://203.0.113.10/api/v1/health"
    assert plain.headers["location"] == "http://203.0.113.10/api/v1/health"


# ======================================================================================== VPS


def test_authorized_keys_line_restricted() -> None:
    lines = [
        ln
        for ln in _code((VPS / "authorized_keys.example").read_text(encoding="utf-8")).splitlines()
        if ln.strip()
    ]
    assert len(lines) == 1
    opts, keytype, _key, comment = lines[0].split(" ")
    assert keytype == "ssh-ed25519" and comment == "feelings-tunnel"
    assert opts == (
        f'restrict,port-forwarding,permitlisten="127.0.0.1:{TUNNEL_PORT}",command="/bin/false"'
    )
    # Ничего из запрещённого restrict обратно не включено.
    for opt in ("pty", "agent-forwarding", "x11-forwarding", "user-rc", "permitopen"):
        assert opt not in opts


def test_authorized_keys_line_matches_vps_instruction() -> None:
    """Справочный шаблон и задание агенту VPS (docs/VPS_TUNNEL_SETUP.md) не расходятся."""
    doc = (ROOT / "docs" / "VPS_TUNNEL_SETUP.md").read_text(encoding="utf-8")
    assert (
        f'restrict,port-forwarding,permitlisten="127.0.0.1:{TUNNEL_PORT}",command="/bin/false" ssh-ed25519'
        in doc
    )
    ps = (PC / "New-TunnelKey.ps1").read_text(encoding="utf-8-sig")
    assert (
        'restrict,port-forwarding,permitlisten=`"127.0.0.1:$TunnelPort`",command=`"/bin/false`"'
        in ps
    )
    assert "[int]$TunnelPort = 18080" in ps


def test_sshd_match_block() -> None:
    text = _code((VPS / "sshd_config-feelings-tunnel.conf").read_text(encoding="utf-8"))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    assert lines[0] == "Match User feelings-tunnel"
    body = set(lines[1:])
    for need in (
        "AllowTcpForwarding remote",
        "PermitOpen none",
        f"PermitListen 127.0.0.1:{TUNNEL_PORT}",
        "GatewayPorts no",
        "PermitTTY no",
        "X11Forwarding no",
        "AllowAgentForwarding no",
        "ForceCommand /bin/false",
        "ClientAliveInterval 15",
    ):
        assert need in body, need


# Единственная процедура настройки VPS — docs/VPS_TUNNEL_SETUP.md (буквальный Caddyfile);
# infra/tunnel/vps/Caddyfile — тот же текст с 203.0.113.10 (ревью A6 MAJOR-1). caddy adapt обоих
# и совпадение блока Match проверяет test_local_tunnel_a8.py; здесь — совпадение текста, отсутствие
# переменных окружения и bind.

IP = "203.0.113.10"
STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"
PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"


@pytest.fixture(scope="module")
def vps_caddy() -> str:
    return (VPS / "Caddyfile").read_text(encoding="utf-8")


def _doc_caddyfile() -> str:
    blocks = re.findall(r"```caddyfile\n(.*?)```", DOC_VPS.read_text(encoding="utf-8"), re.S)
    assert len(blocks) == 1
    return str(blocks[0])


def _code_lines(text: str) -> list[str]:
    return [ln.rstrip() for ln in _code(text).splitlines() if ln.strip()]


def test_vps_template_is_doc_caddyfile(vps_caddy: str) -> None:
    """Ревью A6 MAJOR-1, MINOR-9: шаблон — это Caddyfile из задания агенту VPS (с <IP> →
    203.0.113.10) строка в строку; единственное отличие — явные ``http_port 80``/``https_port 443``
    (место правки для варианта с nginx; по умолчанию они те же)."""
    doc = _doc_caddyfile().replace("<IP>", IP)
    assert "<IP>" not in doc
    tmpl = [ln for ln in _code_lines(vps_caddy) if ln not in ("\thttp_port 80", "\thttps_port 443")]
    assert len(tmpl) == len(_code_lines(vps_caddy)) - 2
    assert _code_lines(doc) == tmpl
    # Необязательный bind — закомментирован в обоих, в блоке сайта.
    assert "\t# bind <IP>" in _doc_caddyfile().splitlines()
    assert f"\t# bind {IP}" in vps_caddy.splitlines()


def test_vps_caddy_has_no_environment_variables(vps_caddy: str) -> None:
    """Переменных окружения у Caddy на VPS нет ни в шаблоне, ни в задании, ни в LOCAL.md: всё
    меняется правкой /etc/caddy/Caddyfile (ревью A6 MAJOR-1)."""
    assert "{$" not in vps_caddy and "{$" not in _doc_caddyfile()
    for text in (vps_caddy, DOC_VPS.read_text("utf-8"), DOC_LOCAL.read_text("utf-8")):
        for var in ("FEELINGS_PUBLIC_HOST", "FEELINGS_ACME_DIR", "CADDY_HTTP_PORT",
                    "CADDY_HTTPS_PORT", "systemctl edit caddy"):  # fmt: skip
            assert var not in text, var
    nginx = (VPS / "nginx-acme.conf.example").read_text("utf-8")
    assert "CADDY_HTTP" not in nginx and "https_port 8443" in nginx and "http_port 8081" in nginx


def test_vps_caddy_proxies_only_to_loopback(vps_caddy: str) -> None:
    code = _code(vps_caddy)
    upstreams = re.findall(r"^\s*reverse_proxy\s+(\S+)", code, re.M)
    assert upstreams == [f"127.0.0.1:{TUNNEL_PORT}"]
    # Никаких других источников ответа: файлы и прочие прокси на VPS не раздаются.
    assert not re.search(r"^\s*(file_server|root|php_fastcgi|forward_proxy)\b", code, re.M)


def test_vps_caddy_ip_certificate_shortlived(vps_caddy: str) -> None:
    code = _code(vps_caddy)
    m = re.search(r"issuer acme \{\n(?P<body>.*?)\n\t\t\}\n", code, re.S)
    assert m, "issuer acme обязателен: для IP Caddy без него выдаёт свой сертификат"
    body = [ln.split() for ln in m["body"].splitlines() if ln.strip()]
    keys = [ln[0] for ln in body]
    assert ["profile", "shortlived"] in body
    # Каталог ACME у issuer acme — `dir` (подкоманды `ca` у него нет: caddy adapt отвергает);
    # процедура начинается со staging.
    assert "dir" in keys and "ca" not in keys
    assert ["dir", STAGING] in body
    assert re.search(rf"^{re.escape(IP)} \{{$", code, re.M)
    assert re.search(rf"^\tdefault_sni {re.escape(IP)}$", code, re.M)


def test_vps_caddy_log_filtered_like_stand(vps_caddy: str) -> None:
    """Журнал ошибок VPS (502 при выключенном ПК) — без адреса и заголовков запроса, как у
    стенда; журнала доступа нет."""
    code = _code(vps_caddy)
    prod = _code((DEPLOY / "Caddyfile").read_text(encoding="utf-8"))

    def log_block(text: str) -> str:
        start = text.index("log default {")
        return text[start : text.index("\n\t}\n", start)]

    assert log_block(code) == log_block(prod)
    site = code[code.index(f"{IP} {{") :]
    assert not re.search(r"^\s*log(\s|$)", site, re.M)


def _adapt(path: Path, home: Path) -> dict[str, Any]:
    r = subprocess.run(
        [CADDY or "caddy", "adapt", "--config", str(path), "--adapter", "caddyfile"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home)}, capture_output=True, text=True,
        check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return cast(dict[str, Any], json.loads(r.stdout))


def test_caddy_required_when_requested() -> None:
    """В CI caddy обязателен (FEELINGS_TEST_REQUIRE_CADDY=1): проверки caddy adapt и запуска не
    должны тихо пропускаться (ревью A6 MINOR-9, наблюдение A8 Н-4)."""
    if REQUIRE_CADDY:
        assert CADDY and Path(CADDY).is_file(), "FEELINGS_TEST_CADDY не задан или файла нет"


@needs_caddy
@pytest.mark.parametrize("acme_dir", [STAGING, PRODUCTION])
def test_vps_caddy_adapts(tmp_path: Path, vps_caddy: str, acme_dir: str) -> None:
    """Шаблон как есть (staging) и после правки строки dir на боевой каталог (шаг 4 задания)."""
    cfg_path = tmp_path / "Caddyfile"
    text = vps_caddy.replace(f"dir {STAGING}", f"dir {acme_dir}")
    cfg_path.write_text(text, encoding="utf-8")
    cfg = _adapt(cfg_path, tmp_path)
    (policy,) = cfg["apps"]["tls"]["automation"]["policies"]
    assert policy["subjects"] == [IP]
    (issuer,) = policy["issuers"]
    assert issuer["module"] == "acme" and issuer["profile"] == "shortlived"
    assert issuer["ca"] == acme_dir
    (srv,) = cfg["apps"]["http"]["servers"].values()
    assert srv["listen"] == [":443"]  # без bind — все адреса (VPS без конфликтов на 443)


def _with_bind(vps_caddy: str, addr: str) -> str:
    out = vps_caddy.replace(f"\t# bind {IP}\n", f"\tbind {addr}\n")
    assert out != vps_caddy
    return out


@needs_caddy
def test_vps_caddy_bind_adapts_to_single_address(tmp_path: Path, vps_caddy: str) -> None:
    cfg_path = tmp_path / "Caddyfile"
    cfg_path.write_text(_with_bind(vps_caddy, IP), encoding="utf-8")
    (srv,) = _adapt(cfg_path, tmp_path)["apps"]["http"]["servers"].values()
    assert srv["listen"] == [f"{IP}:443"]


def _listening(port: int) -> set[str]:
    """Адреса IPv4/IPv6, на которых слушает TCP-порт (по /proc/net/tcp*)."""
    found: set[str] = set()
    for name, fam in (("/proc/net/tcp", socket.AF_INET), ("/proc/net/tcp6", socket.AF_INET6)):
        path = Path(name)
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            parts = line.split()
            if parts[3] != "0A":  # LISTEN
                continue
            hexaddr, hexport = parts[1].split(":")
            if int(hexport, 16) != port:
                continue
            raw = bytes.fromhex(hexaddr)
            if fam == socket.AF_INET:
                found.add(socket.inet_ntop(fam, raw[::-1]))
            else:
                words = b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4))
                found.add(socket.inet_ntop(fam, words))
    return found


@pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="нет /proc/net/tcp")
@needs_caddy
def test_vps_caddy_bind_redirect_not_on_wildcard(tmp_path: Path, vps_caddy: str) -> None:
    """С ``bind`` и сайт, и автоматическая переадресация HTTP→HTTPS (её сервер создаётся при
    запуске, в ``caddy adapt`` его нет) слушают только заданный адрес; админ-интерфейс — только
    127.0.0.1:2019 (здесь — свободный порт). Запуск настоящего Caddy: адрес 127.0.0.2 вместо
    внешнего, свободные порты вместо 80/443, каталог ACME недоступен (сеть не нужна)."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    http_p, https_p, admin_p = _free_port(), _free_port(), _free_port()
    text = _with_bind(vps_caddy, "127.0.0.2")
    text = text.replace("\thttp_port 80\n", f"\thttp_port {http_p}\n")
    text = text.replace("\thttps_port 443\n", f"\thttps_port {https_p}\n")
    text = text.replace("\n{\n", f"\n{{\n\tadmin 127.0.0.1:{admin_p}\n", 1)
    text = text.replace(f"dir {STAGING}", "dir https://127.0.0.1:9/directory")
    assert f"http_port {http_p}" in text and f"https_port {https_p}" in text
    cfg_path = tmp_path / "Caddyfile"
    cfg_path.write_text(text, encoding="utf-8")
    bound = "127.0.0.2"
    with _caddy_run(cfg_path, tmp_path, (bound, http_p), (bound, https_p), ("127.0.0.1", admin_p)):
        assert _listening(https_p) == {"127.0.0.2"}
        assert _listening(http_p) == {"127.0.0.2"}  # переадресация HTTP→HTTPS — не на всех адресах
        assert _listening(admin_p) == {"127.0.0.1"}


# ----------------------------------------------------------------- docs/VPS_TUNNEL_SETUP.md


def test_vps_doc_procedure_fixes() -> None:
    """Ревью A6 MINOR-1…4 и решение A0 о bind: формулировки задания агенту VPS, которое он
    выполняет буквально."""
    doc = DOC_VPS.read_text(encoding="utf-8")
    # MINOR-1: глобальную пересылку не включать; проверяется DisableForwarding.
    assert "должен быть `yes`, или хотя бы `remote`" not in doc
    assert "disableforwarding" in doc and "Пересылку портов для всех не включай" in doc
    # MINOR-2: учётная запись не заблокирована при UsePAM no.
    assert "sudo usermod -p '*' feelings-tunnel" in doc and "usepam" in doc
    # MINOR-3: ssh-keyscan с запасным путём через 127.0.0.1 и заменой адреса.
    assert "ssh-keyscan -t ed25519 -p <порт ssh> 127.0.0.1" in doc
    assert "s/^127\\.0\\.0\\.1 /<IP> /" in doc
    # MINOR-4: откат — сначала оборвать подключение, блок Match назван явно.
    rollback = doc[doc.index("## Откат") :]
    assert rollback.index("pkill -u feelings-tunnel") < rollback.index("userdel -r feelings-tunnel")
    assert "Match User feelings-tunnel" in rollback
    # bind: проверка адреса на интерфейсе и слушающих сокетов.
    assert "ip -4 -br addr" in doc
    assert "127.0.0.1:2019" in doc and "sudo ss -ltnp | grep caddy" in doc


# ============================================================================ .env и секреты


def test_pc_env_template_no_secret_values() -> None:
    values = _env_values(PC_EXAMPLE)
    for var in (*SECRET_VARS, "FEELINGS_DOMAIN", "VPS_HOST", "TUNNEL_KEY_DIR"):
        assert values.get(var, "") == "", var
    assert values["FEELINGS_ENV"] == "staging"
    assert values["TUNNEL_USER"] == "feelings-tunnel"
    assert values["TUNNEL_REMOTE_PORT"] == TUNNEL_PORT
    assert values["VPS_SSH_PORT"] == "22"
    assert values["FEELINGS_SECRETS_DIR"] == "../tunnel/pc/secrets"
    # Те же переменные, что у стенда (их заполняет gen_secrets.py и требует compose стенда).
    missing = set(_env_values(PROD_EXAMPLE)) - set(values)
    assert not missing, missing


def test_pc_secrets_ignored_by_git() -> None:
    paths = [
        "infra/tunnel/pc/.env",
        "infra/tunnel/pc/secrets/postgres_superuser_password",
        "infra/tunnel/pc/admin-token.txt",
        "infra/tunnel/pc/backups/feelings-x.dump",
    ]
    r = subprocess.run(
        ["git", "check-ignore", *paths], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert sorted(r.stdout.split()) == sorted(paths)


def test_gen_secrets_with_pc_template(tmp_path: Path) -> None:
    r = subprocess.run(
        ["python3", "-I", str(GEN), "--dir", str(tmp_path), "--example", str(PC_EXAMPLE)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 1  # остались переменные для ручного ввода
    env = tmp_path / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    secret_file = tmp_path / "secrets" / "postgres_superuser_password"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    values = _env_values(env)
    for var in (
        "FEELINGS_OWNER_DB_PASSWORD", "FEELINGS_API_DB_PASSWORD", "FEELINGS_WORKER_DB_PASSWORD",
        "FEELINGS_ADMIN_DB_PASSWORD", "FEELINGS_TELEGRAM_WEBHOOK_SECRET", "FEELINGS_SESSION_SECRET",
        "FEELINGS_ENCRYPTION_KEYS", "FEELINGS_MEMORY_FINGERPRINT_KEY",
    ):  # fmt: skip
        assert len(values[var]) >= 32, var
        assert values[var] not in r.stdout + r.stderr, var
    assert values["VPS_SSH_PORT"] == "22" and values["FEELINGS_ENV"] == "staging"
    assert values["FEELINGS_ADMIN_TOKEN_SHA256"] == ""
    assert "задать вручную: FEELINGS_TELEGRAM_BOT_TOKEN" in r.stdout


# ---------------------------------------------------------------------- нет секретов в наборе

_DOC_NETS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8")
]
_IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
_SECRET_PATTERNS = (
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),  # токен бота
    re.compile(r"sk-or-[A-Za-z0-9-]{10,}"),  # ключ OpenRouter
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI(?!EXAMPLE)[A-Za-z0-9+/]{43}"),
)


def _kit_files() -> list[Path]:
    files = [p for p in TUNNEL.rglob("*") if p.is_file()]
    return [*files, ROOT / "docs" / "LOCAL.md"]


def test_kit_files_tracked_or_ignored_cleanly() -> None:
    """В наборе нет рабочих файлов с секретами (на случай запуска теста на ПК оператора)."""
    names = {p.name for p in _kit_files()}
    assert not names & {".env", "id_ed25519", "known_hosts", "postgres_superuser_password"}


def test_kit_has_no_secrets_and_no_real_ips() -> None:
    for path in _kit_files():
        text = path.read_text(encoding="utf-8-sig")
        for pattern in _SECRET_PATTERNS:
            assert not pattern.search(text), (path, pattern.pattern)
        for ip in _IPV4.findall(text):
            addr = ipaddress.ip_address(ip)
            assert addr.is_unspecified or any(addr in n for n in _DOC_NETS), (path, ip)


# ------------------------------------------------------------------------- файлы для Windows


def test_windows_line_endings_and_encoding() -> None:
    """С Windows-клона (core.autocrlf) скрипты контейнеров остаются с LF; скрипты PowerShell —
    UTF-8 с BOM (иначе Windows PowerShell 5.1 читает русский текст как cp1251)."""
    attrs = (TUNNEL / ".gitattributes").read_text(encoding="utf-8")
    assert re.search(r"^\* text=auto eol=lf$", attrs, re.M)
    r = subprocess.run(
        ["git", "check-attr", "eol", "--", "infra/tunnel/pc/tunnel-entrypoint.sh",
         "infra/tunnel/pc/caddy-http.sh", "infra/tunnel/vps/Caddyfile",
         "infra/tunnel/vps/authorized_keys.example"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert r.stdout.count("eol: lf") == 4, r.stdout
    scripts = sorted(PC.glob("*.ps1"))
    assert {p.name for p in scripts} >= {
        "New-TunnelKey.ps1", "Start-Local.ps1", "Stop-Local.ps1", "Test-Local.ps1",
        "Backup-Local.ps1", "_Common.ps1",
    }  # fmt: skip
    for p in scripts:
        assert p.read_bytes().startswith(b"\xef\xbb\xbf"), p


def test_powershell_never_prints_bot_token() -> None:
    """Токен бота используется только в адресе запроса getWebhookInfo и в маскировке ошибок."""
    for p in PC.glob("*.ps1"):
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            if "FEELINGS_TELEGRAM_BOT_TOKEN" not in line:
                continue
            assert "Write-" not in line, (p.name, line)
            assert (
                "Invoke-RestMethod" in line
                or "$token = $Cfg[" in line
                or "$ManualVars" in line
                or "'FEELINGS_TELEGRAM_BOT_TOKEN', 'FEELINGS_BOT_USERNAME'" in line
            ), (p.name, line)


# ------------------------------------------------------------------- скрипты запуска на ПК


def _ps(name: str) -> str:
    return (PC / name).read_text(encoding="utf-8-sig")


def _ps_code(name: str) -> str:
    """Текст скрипта без справки ``<# … #>`` и комментариев ``#`` до конца строки."""
    text = re.sub(r"<#.*?#>", "", _ps(name), flags=re.S)
    return _code(text)


def test_start_local_migrations_only_with_switch_confirmation_and_backup() -> None:
    """Ревью A6 MAJOR-2 (CLAUDE.md, RoadMap §4, АР-4/АР-59): по умолчанию схема не меняется;
    db-init, миграции и роли — только внутри ветки ``-Migrate``, после подтверждения «да» и
    успешной резервной копии; неуспех копии — выход до миграций."""
    code = _ps_code("Start-Local.ps1")
    assert re.search(r"\[switch\]\$Migrate\b", code)
    assert "NoMigrate" not in _ps("Start-Local.ps1")
    branch_start = code.index("if ($Migrate) {")
    branch_end = code.index("} elseif (-not $atHead) {")
    branch = code[branch_start:branch_end]
    ops = ["run --rm db-init", "run --rm migrate", "run --rm db-roles"]
    for op in ops:
        assert code.count(op) == 1 and op in branch, op  # только в ветке -Migrate
    first_op = min(branch.index(op) for op in ops)
    # Порядок: подтверждение → копия (с отказом при ошибке) → операции со схемой.
    ask = branch.index("Read-Host")
    assert "-ne 'да'" in branch[ask:first_op]
    backup = branch.index("Backup-Local.ps1")
    assert ask < backup < first_op
    catch = branch[backup:first_op]
    assert "catch {" in catch and "exit 3" in catch
    # Ревизии показываются (только чтение) до ветки; без -Migrate при отставании — остановка.
    pre = code[:branch_start]
    assert "alembic heads" in pre and "alembic current" in pre
    assert "run --rm migrate" not in pre
    tail = code[branch_end:]
    assert tail.index("exit 3") < tail.index("up -d --wait --wait-timeout 300")


def test_local_md_first_start_uses_migrate() -> None:
    local = DOC_LOCAL.read_text(encoding="utf-8")
    assert "Start-Local.ps1 -Migrate" in local and "-NoMigrate" not in local
    assert "АР-59" in local
    decisions = (ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
    row = next(ln for ln in decisions.splitlines() if ln.startswith("| 2026-11-30 | АР-59 |"))
    # АР-59 подтверждён оператором 2026-12-02 (A0): запись о решении, толкование -Migrate и 152-ФЗ.
    assert "Решение оператора (2026-12-02)" in row and "-Migrate" in row and "152-ФЗ" in row


def test_start_local_checks_compose_version_and_protects_secrets() -> None:
    """Ревью A6 MINOR-7 и MINOR-11: Compose ≥ 2.24.4 (тег !override) и права .env/secrets\\ —
    только текущей учётной записи Windows."""
    code = _ps_code("Start-Local.ps1")
    common = _ps_code("_Common.ps1")
    assert "[version]'2.24.4'" in common
    assert code.index("Test-ComposeVersion") < code.index("Invoke-Dc build")
    assert "Protect-UserOnly $EnvFile" in code
    assert "Protect-UserOnly (Join-Path $PcDir 'secrets')" in code
    assert code.index("Protect-UserOnly $EnvFile") < code.index("$cfg = Read-DotEnv")
    assert "/inheritance:r" in common and "/grant:r" in common
    assert "Compose 2.24.4" in DOC_LOCAL.read_text(encoding="utf-8")


def test_test_local_reads_only_current_tunnel_run() -> None:
    """Ревью A6 MINOR-10: журнал туннеля — только с последнего запуска контейнера."""
    code = _ps_code("Test-Local.ps1")
    assert "{{.State.StartedAt}}" in code
    assert "docker logs --since $started $id" in code
    assert "--tail" not in code


def test_local_md_security_and_botfather_notes() -> None:
    """Ревью A6 MINOR-5 и MINOR-12."""
    local = DOC_LOCAL.read_text(encoding="utf-8")
    assert "трафик через VPS идёт в открытом виде" in local
    assert "X-Telegram-Bot-Api-Secret-Token" in local and "152-ФЗ" in local
    assert "BotFather" in local and "запасной путь: домен" in local


def test_gen_secrets_missing_example_creates_nothing(tmp_path: Path) -> None:
    """Наблюдение A8 Н-3: несуществующий шаблон — понятная ошибка до создания любых файлов."""
    r = subprocess.run(
        ["python3", "-I", str(GEN), "--dir", str(tmp_path), "--example", str(tmp_path / "нет")],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 2
    assert "нет шаблона" in r.stderr and "Traceback" not in r.stderr
    assert list(tmp_path.iterdir()) == []


def test_nginx_acme_example_is_only_location_block() -> None:
    """Пример для nginx копируют целиком: вне комментариев — ровно один блок location (MINOR-A r2)."""
    text = (ROOT / "infra/tunnel/vps/nginx-acme.conf.example").read_text(encoding="utf-8")
    code = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert code == [
        "location ^~ /.well-known/acme-challenge/ {",
        "    proxy_pass http://127.0.0.1:8081;",
        "    proxy_set_header Host $host;",
        "}",
    ]

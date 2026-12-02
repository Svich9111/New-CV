"""A8: негативные проверки набора «запуск на ПК оператора через обратный SSH-туннель на VPS».

Дополняет ``test_local_tunnel.py`` (A7). Без Docker-демона, без сети и без VPS:

- ``tunnel-entrypoint.sh`` с подставным ``ssh``: пустые и кривые переменные, пробелы в путях,
  пустой known_hosts/ключ; обратный порт ни при каких значениях переменных ``.env`` не
  открывается не на 127.0.0.1 (аргументы не размножаются; если есть настоящий ``ssh`` —
  ``FEELINGS_TEST_SSH`` или PATH — ``ssh -G`` либо отвергает аргументы, либо видит только
  ``[127.0.0.1]``);
- ``caddy-http.sh``: отказ на изменённом Caddyfile стенда, команда при отказе не запускается;
  итог — только ``:8080`` без TLS (``caddy adapt``, если есть caddy);
- ``docker compose config`` (если есть CLI) при враждебных значениях ``.env``: порты только у
  Caddy на 127.0.0.1, БД и Redis не в сети edge, цель туннеля не переопределяется, путь ключа
  с пробелами — один том только для чтения;
- согласованность docs/VPS_TUNNEL_SETUP.md и infra/tunnel/vps: Caddyfile (в том числе
  ``caddy adapt`` обоих), блок Match, строка authorized_keys (+ New-TunnelKey.ps1, LOCAL.md);
- секреты: шаблон ``.env`` ПК, отсутствие реальных IP/токенов в документации VPS,
  ``gen_secrets.py`` с ``--example`` и без него;
- раунд 2: формат значений .env в точке входа туннеля (код 78), known_hosts из комментариев,
  ``gen_secrets.py`` без шаблона (код 2, файлов нет); настоящий Caddy: ``bind`` — только
  заданный адрес (и у переадресации HTTP→HTTPS), админ-интерфейс — loopback; цепочка
  Caddy VPS → Caddy ПК — поддельные X-Forwarded-* клиента до API не доходят; LOCAL.md
  управляет VPS только через docs/VPS_TUNNEL_SETUP.md.

Данные выдуманные. ТЗ: раздел 9 (безопасность, секреты), 10 (инфраструктура), ФТ-25/26
(хранение и защита данных), DECISIONS АР-33/АР-45 (staging)."""

# ruff: noqa: S603, S607, S108
# Фиксированные команды теста (sh, ssh, docker, python3, caddy) с аргументами из теста.

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "deploy"
TUNNEL = ROOT / "infra" / "tunnel"
PC = TUNNEL / "pc"
VPS = TUNNEL / "vps"
DOC_VPS = ROOT / "docs" / "VPS_TUNNEL_SETUP.md"
DOC_LOCAL = ROOT / "docs" / "LOCAL.md"
PROD_COMPOSE = DEPLOY / "docker-compose.prod.yml"
PC_COMPOSE = PC / "docker-compose.tunnel.yml"
PC_EXAMPLE = PC / ".env.pc.example"
PROD_EXAMPLE = DEPLOY / ".env.prod.example"
ENTRYPOINT = PC / "tunnel-entrypoint.sh"
CADDY_HTTP = PC / "caddy-http.sh"
GEN = DEPLOY / "gen_secrets.py"
DOCKER = shutil.which("docker")
CADDY = os.environ.get("FEELINGS_TEST_CADDY") or shutil.which("caddy")
SSH = os.environ.get("FEELINGS_TEST_SSH") or shutil.which("ssh")
PORT = "18080"
AUTH_OPTS = f'restrict,port-forwarding,permitlisten="127.0.0.1:{PORT}",command="/bin/false"'


def _env_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def _code(text: str) -> str:
    return "\n".join(line.split("#", 1)[0].rstrip() for line in text.splitlines())


# ===================================================================== туннель: подставной ssh


@pytest.fixture
def tun(tmp_path: Path) -> dict[str, str]:
    """Окружение точки входа туннеля: подставной ``ssh`` пишет argv через NUL (значения с
    переводами строк не склеиваются)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "%s\\0" "$@" > "$FAKE_SSH_ARGS"\n', encoding="utf-8")
    ssh.chmod(0o755)
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "id_ed25519").write_text("not a real key\n", encoding="utf-8")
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
        "VPS_SSH_PORT": "22",
        "TUNNEL_USER": "feelings-tunnel",
        "TUNNEL_REMOTE_PORT": PORT,
        "TUNNEL_TARGET": "caddy:8080",
    }


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(ENTRYPOINT)], env=env, capture_output=True, text=True, check=False
    )


def _args(env: dict[str, str]) -> list[str]:
    raw = Path(env["FAKE_SSH_ARGS"]).read_bytes().decode()
    return raw.split("\0")[:-1]


def _template(env: dict[str, str]) -> list[str]:
    """Аргументы ssh при эталонных значениях — для сравнения формы командной строки."""
    return [
        "-F", "/dev/null", "-N", "-T", "-i", f"{env['TMPDIR']}/id_ed25519",
        "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
        "-o", "PasswordAuthentication=no", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={env['TUNNEL_KEY_MOUNT']}/known_hosts",
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
        "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=20", "-o", "LogLevel=ERROR",
        "-p", env["VPS_SSH_PORT"],
        "-R", f"127.0.0.1:{env['TUNNEL_REMOTE_PORT']}:{env['TUNNEL_TARGET']}",
        "--", f"{env['TUNNEL_USER']}@{env['VPS_HOST']}",
    ]  # fmt: skip


def test_tunnel_reference_argv_exact(tun: dict[str, str]) -> None:
    """Эталон: аргументы ssh — ровно такие (никаких лишних -o/-L/-D/-g)."""
    r = _run(tun)
    assert r.returncode == 0, r.stderr
    assert _args(tun) == _template(tun)


@pytest.mark.parametrize("var", ["VPS_SSH_PORT", "TUNNEL_USER", "TUNNEL_REMOTE_PORT"])
def test_tunnel_empty_optional_falls_back_to_default(tun: dict[str, str], var: str) -> None:
    """Пустое значение в .env (``VAR=``) — значение по умолчанию, а не ``127.0.0.1::…``."""
    defaults = {"VPS_SSH_PORT": "22", "TUNNEL_USER": "feelings-tunnel", "TUNNEL_REMOTE_PORT": PORT}
    tun[var] = ""
    r = _run(tun)
    assert r.returncode == 0, r.stderr
    assert _args(tun) == _template(tun | {var: defaults[var]})


@pytest.mark.parametrize("value", ["", None])
def test_tunnel_empty_or_unset_vps_host_refused(tun: dict[str, str], value: str | None) -> None:
    env = dict(tun)
    if value is None:
        env.pop("VPS_HOST")
    else:
        env["VPS_HOST"] = value
    r = _run(env)
    assert r.returncode != 0
    assert "VPS_HOST" in r.stderr
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()


@pytest.mark.parametrize("name", ["id_ed25519", "known_hosts"])
def test_tunnel_empty_key_or_known_hosts_refused(tun: dict[str, str], name: str) -> None:
    """Пустой known_hosts (файл есть, строки ssh-keyscan нет) — отказ 78, а не доверие
    первому ключу; пустой ключ — тоже 78."""
    (Path(tun["TUNNEL_KEY_MOUNT"]) / name).write_text("", encoding="utf-8")
    r = _run(tun)
    assert r.returncode == 78
    assert name in r.stderr
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()
    assert not (Path(tun["TMPDIR"]) / "id_ed25519").exists()


def test_tunnel_missing_key_dir_refused(tun: dict[str, str], tmp_path: Path) -> None:
    tun["TUNNEL_KEY_MOUNT"] = str(tmp_path / "нет такого каталога")
    r = _run(tun)
    assert r.returncode == 78
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()


def test_tunnel_unwritable_workdir_stops_before_ssh(tun: dict[str, str], tmp_path: Path) -> None:
    """Копию ключа сделать некуда — ssh не запускается (set -e), ключ не берётся «как есть»."""
    tun["TMPDIR"] = str(tmp_path / "нет-tmpfs")
    r = _run(tun)
    assert r.returncode != 0
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()


def test_tunnel_paths_with_spaces(tun: dict[str, str], tmp_path: Path) -> None:
    """Каталог ключа и рабочий каталог с пробелами: каждый путь — один аргумент ssh, копия
    ключа — 600. (В контейнере пути фиксированы: /run/tunnel и /tmp; путь Windows с пробелами
    проверяется в compose — test_merged_compose_key_dir_with_spaces.)"""
    keys = tmp_path / "Ivan Petrov" / ".feelings tunnel"
    keys.mkdir(parents=True)
    for f in ("id_ed25519", "known_hosts"):
        shutil.copy(Path(tun["TUNNEL_KEY_MOUNT"]) / f, keys / f)
    work = tmp_path / "work dir"
    work.mkdir()
    tun |= {"TUNNEL_KEY_MOUNT": str(keys), "TMPDIR": str(work)}
    r = _run(tun)
    assert r.returncode == 0, r.stderr
    assert _args(tun) == _template(tun)
    assert stat.S_IMODE((work / "id_ed25519").stat().st_mode) == 0o600


_HOSTILE: list[tuple[str, str]] = [
    ("TUNNEL_REMOTE_PORT", "0.0.0.0:18080"),
    ("TUNNEL_REMOTE_PORT", "*:18080"),
    ("TUNNEL_REMOTE_PORT", "[::]:18080"),
    ("TUNNEL_REMOTE_PORT", ":18080"),
    ("TUNNEL_REMOTE_PORT", "localhost:18080"),
    ("TUNNEL_REMOTE_PORT", "18080:0.0.0.0"),
    ("TUNNEL_REMOTE_PORT", "18080 -g"),
    ("TUNNEL_REMOTE_PORT", "18080\n-R0.0.0.0:18081:caddy:8080"),
    ("TUNNEL_REMOTE_PORT", "-g"),
    ("TUNNEL_REMOTE_PORT", "abc"),
    ("VPS_HOST", "203.0.113.10 -R 0.0.0.0:18081:caddy:8080"),
    ("VPS_HOST", "-oProxyCommand=id"),
    ("VPS_HOST", "203.0.113.10\n-g"),
    ("VPS_HOST", "   "),
    ("TUNNEL_USER", "-oRemoteForward=0.0.0.0:18081 caddy:8080 #"),
    ("TUNNEL_USER", "-gR0.0.0.0:18081:caddy:8080"),
    ("TUNNEL_USER", "-oGatewayPorts=yes #"),
    ("TUNNEL_USER", "a b"),
    ("VPS_SSH_PORT", "22 -g"),
    ("VPS_SSH_PORT", "-g"),
    ("VPS_SSH_PORT", "22\n-R0.0.0.0:18081:caddy:8080"),
]


@pytest.mark.parametrize(("var", "value"), _HOSTILE)
def test_tunnel_never_binds_beyond_loopback(tun: dict[str, str], var: str, value: str) -> None:
    """ТЗ 9 (безопасность): какое бы значение ни попало в .env, точка входа передаёт его ssh
    одним аргументом в фиксированной позиции; единственный обратный проброс начинается с
    ``127.0.0.1:``. С настоящим ssh — ``ssh -G`` такие аргументы отвергает или видит только
    ``[127.0.0.1]`` и ``gatewayports no``."""
    tun[var] = value
    r = _run(tun)
    if r.returncode != 0:  # точка входа отказала сама (например, пустой хост)
        assert not Path(tun["FAKE_SSH_ARGS"]).exists()
        return
    args = _args(tun)
    assert len(args) == len(_template(tun))
    assert args == _template(tun)
    forwards = [args[i + 1] for i, a in enumerate(args) if a == "-R"]
    assert len(forwards) == 1 and forwards[0].startswith("127.0.0.1:")
    if SSH is None:
        return
    g = subprocess.run(
        [SSH, "-G", *args], capture_output=True, text=True, check=False, timeout=20,
        env={"PATH": "/usr/bin:/bin", "HOME": tun["TMPDIR"]},
    )  # fmt: skip
    if g.returncode != 0:
        return  # ssh отверг командную строку — подключения не будет
    cfg = g.stdout.splitlines()
    rf = [ln for ln in cfg if ln.startswith("remoteforward ")]
    assert rf, g.stdout
    for ln in rf:
        assert ln.startswith("remoteforward [127.0.0.1]:"), ln
    assert "gatewayports no" in cfg
    assert not [ln for ln in cfg if ln.startswith(("localforward ", "dynamicforward "))]
    assert not [ln for ln in cfg if ln.startswith("proxycommand ")]


def test_tunnel_target_not_taken_from_env_file() -> None:
    """Цель проброса — литерал compose (caddy:8080), а не переменная .env."""
    text = PC_COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+TUNNEL_TARGET: caddy:8080$", text, re.M)
    assert "${TUNNEL_TARGET" not in text
    assert "env_file" not in _code(text)


# ================================================================================ caddy-http.sh


def _caddy_http(src: Path, dst: Path, *cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(CADDY_HTTP), str(src), str(dst), *cmd],
        capture_output=True, text=True, check=False,
    )  # fmt: skip


_STAND = (DEPLOY / "Caddyfile").read_text(encoding="utf-8")
_SITE = "{$FEELINGS_DOMAIN} {"
_TLS = "\ttls {$FEELINGS_TLS}"


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda s: s.replace(_TLS, "    tls {$FEELINGS_TLS}"), id="tls-spaces"),
        pytest.param(lambda s: s.replace(_TLS, _TLS + " "), id="tls-trailing-space"),
        pytest.param(lambda s: s.replace(_TLS, "\ttls internal"), id="tls-internal"),
        pytest.param(lambda s: s.replace(_TLS, _TLS + "\n" + _TLS), id="tls-twice"),
        pytest.param(lambda s: s.replace(_SITE, "{$FEELINGS_DOMAIN}, www {"), id="site-list"),
        pytest.param(lambda s: s.replace(_SITE, "{$FEELINGS_DOMAIN} { "), id="site-space"),
        pytest.param(
            lambda s: s.replace(_TLS, _TLS + "\n\theader {\n\t\ttls internal\n\t}"),
            id="extra-nested-tls",
        ),
        pytest.param(lambda s: s + "\n:9090 {\n\ttls internal\n}\n", id="extra-site-tls"),
        pytest.param(lambda s: "", id="empty"),
    ],
)
def test_caddy_http_refuses_and_does_not_exec(tmp_path: Path, mutate) -> None:  # type: ignore[no-untyped-def]
    """Изменённый Caddyfile стенда — код 78, команда (caddy run) НЕ запускается, временный
    файл не остаётся."""
    src = tmp_path / "Caddyfile"
    src.write_text(mutate(_STAND), encoding="utf-8")
    marker = tmp_path / "ran"
    r = _caddy_http(src, tmp_path / "out", "touch", str(marker))
    assert r.returncode == 78, (r.returncode, r.stderr)
    assert "caddy-http.sh" in r.stderr
    assert not marker.exists()
    assert not (tmp_path / "out.src").exists()


def test_caddy_http_missing_source_or_args(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    r = _caddy_http(tmp_path / "нет", tmp_path / "out", "touch", str(marker))
    assert r.returncode != 0 and not marker.exists()
    r2 = subprocess.run(["sh", str(CADDY_HTTP)], capture_output=True, text=True, check=False)
    assert r2.returncode != 0


def test_caddy_http_execs_command_on_success(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    r = _caddy_http(DEPLOY / "Caddyfile", tmp_path / "out", "touch", str(marker))
    assert r.returncode == 0, r.stderr
    assert marker.exists()


@pytest.mark.skipif(CADDY is None, reason="нет caddy — caddy adapt не проверен")
def test_caddy_http_result_adapts_to_plain_http_8080(tmp_path: Path) -> None:
    """Итоговый Caddyfile ПК: один сервер только на :8080, приложения tls нет (TLS — на VPS),
    заголовки безопасности стенда на месте."""
    out = tmp_path / "Caddyfile.http"
    assert _caddy_http(DEPLOY / "Caddyfile", out).returncode == 0
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "FEELINGS_DOMAIN": "203.0.113.10"}
    r = subprocess.run(
        [CADDY or "caddy", "adapt", "--config", str(out), "--adapter", "caddyfile"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    cfg = json.loads(r.stdout)
    servers = cfg["apps"]["http"]["servers"]
    assert [s["listen"] for s in servers.values()] == [[":8080"]]
    assert "tls" not in cfg["apps"]
    assert "Content-Security-Policy" in r.stdout


# ============================================================ docker compose config (CLI)


def _pc_env(tmp: Path, **values: str) -> Path:
    r = subprocess.run(
        ["python3", "-I", str(GEN), "--dir", str(tmp), "--example", str(PC_EXAMPLE)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode in (0, 1), r.stderr
    env = tmp / ".env"
    text = env.read_text(encoding="utf-8")
    base = {
        "FEELINGS_DOMAIN": "203.0.113.10",
        "VPS_HOST": "203.0.113.10",
        "FEELINGS_TELEGRAM_BOT_TOKEN": "123456:test-not-a-token",
        "FEELINGS_BOT_USERNAME": "feelings_test_bot",
        "OPENROUTER_API_KEY": "test-not-a-key",
        "TUNNEL_KEY_DIR": str(tmp / "key"),
    }
    for k, v in (base | values).items():
        line = f"{k}={v}"
        text, n = re.subn(rf"^{k}=.*$", line.replace("\\", "\\\\"), text, flags=re.M)
        if not n:
            text += line + "\n"
    env.write_text(text, encoding="utf-8")
    return env


def _config(env_file: Path) -> dict:  # type: ignore[type-arg]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("FEELINGS_", "OPENROUTER", "VPS_", "TUNNEL_", "COMPOSE_"))
    }
    r = subprocess.run(
        [DOCKER or "docker", "compose", "--env-file", str(env_file), "-f", str(PROD_COMPOSE),
         "-f", str(PC_COMPOSE), "--profile", "ops", "config", "--format", "json"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)  # type: ignore[no-any-return]


@pytest.mark.skipif(DOCKER is None, reason="нет docker CLI")
def test_merged_compose_hostile_env_keeps_loopback(tmp_path: Path) -> None:
    """Враждебные значения .env (порт туннеля 0.0.0.0, TUNNEL_TARGET, лишние переменные) не
    открывают портов: опубликован только caddy на 127.0.0.1:8080; БД и Redis — только во
    внутренней сети data; цель туннеля — литерал caddy:8080."""
    cfg = _config(
        _pc_env(
            tmp_path,
            TUNNEL_REMOTE_PORT="0.0.0.0:18080",
            TUNNEL_TARGET="0.0.0.0:5432",
            VPS_SSH_PORT="22",
        )
    )
    svcs = cfg["services"]
    published = {n: s["ports"] for n, s in svcs.items() if s.get("ports")}
    assert set(published) == {"caddy"}
    assert [p["host_ip"] for p in published["caddy"]] == ["127.0.0.1"]
    for name, s in svcs.items():
        assert s.get("network_mode") is None, name
        assert not s.get("expose"), name
    for name in ("postgres", "redis", "db-init", "migrate", "db-roles"):
        assert set(svcs[name]["networks"]) == {"data"}, name
    edge = {n for n, s in svcs.items() if "edge" in (s.get("networks") or {})}
    assert edge == {"caddy", "api", "tunnel"}
    assert cfg["networks"]["data"]["internal"] is True
    t = svcs["tunnel"]
    assert t["environment"]["TUNNEL_TARGET"] == "caddy:8080"
    assert set(t["environment"]) == {
        "VPS_HOST", "VPS_SSH_PORT", "TUNNEL_USER", "TUNNEL_REMOTE_PORT", "TUNNEL_TARGET",
    }  # fmt: skip


@pytest.mark.skipif(DOCKER is None, reason="нет docker CLI")
@pytest.mark.parametrize("key_dir", ["C:/Users/Ivan Petrov/.feelings-tunnel", "/tmp/a b/key"])
def test_merged_compose_key_dir_with_spaces(tmp_path: Path, key_dir: str) -> None:
    """Каталог ключа с пробелами (профиль Windows «Имя Фамилия») — один том bind, только чтение,
    в /run/tunnel; других томов у туннеля нет."""
    cfg = _config(_pc_env(tmp_path, TUNNEL_KEY_DIR=key_dir))
    (vol,) = cfg["services"]["tunnel"]["volumes"]
    assert vol["type"] == "bind" and vol["target"] == "/run/tunnel"
    assert vol["read_only"] is True
    assert vol["source"].endswith(key_dir.rsplit("/", 1)[-1])
    assert " " in vol["source"]


# ======================================================= VPS: документация ↔ шаблоны


def _doc_caddyfile() -> str:
    blocks = re.findall(r"```caddyfile\n(.*?)```", DOC_VPS.read_text(encoding="utf-8"), re.S)
    assert len(blocks) == 1
    return str(blocks[0])


def _log_block(text: str) -> list[str]:
    code = _code(text)
    start = code.index("log default {")
    end = code.index("\n\t}\n", start)
    return [ln.strip() for ln in code[start:end].splitlines() if ln.strip()]


def test_doc_and_template_caddyfile_log_filter_identical() -> None:
    tmpl = (VPS / "Caddyfile").read_text(encoding="utf-8")
    assert _log_block(_doc_caddyfile()) == _log_block(tmpl)
    for needle in ("request>uri delete", "request>headers delete"):
        assert needle in _log_block(tmpl)


@pytest.mark.parametrize("source", ["doc", "template"])
def test_vps_caddyfile_static_rules(source: str) -> None:
    """Оба Caddyfile VPS: issuer acme с `dir` и `profile shortlived`, без `ca`; прокси только на
    127.0.0.1:18080 с flush_interval -1; журнала доступа и раздачи файлов нет; default_sni."""
    text = _doc_caddyfile() if source == "doc" else (VPS / "Caddyfile").read_text("utf-8")
    code = _code(text)
    m = re.search(r"issuer acme \{\n(?P<body>.*?)\n\t\t\}", code, re.S)
    assert m
    body = [ln.split() for ln in m["body"].splitlines() if ln.strip()]
    assert ["profile", "shortlived"] in body
    keys = [ln[0] for ln in body]
    assert keys.count("dir") == 1 and "ca" not in keys
    assert not re.search(r"^\s*ca\s", code, re.M)
    ups = re.findall(r"^\s*reverse_proxy\s+(.+?)\s*\{?$", code, re.M)
    assert ups in (["127.0.0.1:18080"], ["127.0.0.1:{$TUNNEL_REMOTE_PORT:18080}"]), ups
    assert re.search(r"^\s*flush_interval -1$", code, re.M)
    assert re.search(r"^\s*default_sni \S+$", code, re.M)
    assert not re.search(r"^\s*(file_server|root|php_fastcgi|forward_proxy|ca_root)\b", code, re.M)
    site = code[code.index("\n}\n") :]
    assert not re.search(r"^\s*log(\s|$)", site, re.M)
    assert "max_size 22MiB" in code and "header -Server" in code


@pytest.mark.skipif(CADDY is None, reason="нет caddy — caddy adapt не проверен")
def test_doc_and_template_caddyfile_adapt_equal(tmp_path: Path) -> None:
    """``caddy adapt`` текста из задания агенту VPS (IP подставлен, staging) и справочного шаблона
    дают одинаковый JSON (кроме явных http_port/https_port шаблона)."""
    doc = tmp_path / "doc.Caddyfile"
    doc.write_text(_doc_caddyfile().replace("<IP>", "203.0.113.10"), encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

    def adapt(path: Path, extra: dict[str, str]) -> dict:  # type: ignore[type-arg]
        r = subprocess.run(
            [CADDY or "caddy", "adapt", "--config", str(path), "--adapter", "caddyfile"],
            env=env | extra, capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)  # type: ignore[no-any-return]

    d = adapt(doc, {})
    # Раунд 2: переменных окружения у Caddy VPS нет — шаблон адаптируется как есть.
    t = adapt(VPS / "Caddyfile", {})
    assert t["apps"]["http"].pop("http_port") == 80
    assert t["apps"]["http"].pop("https_port") == 443
    for pol in t["apps"]["tls"]["automation"]["policies"]:
        for iss in pol["issuers"]:
            assert iss.pop("challenges") == {
                "http": {"alternate_port": 80}, "tls-alpn": {"alternate_port": 443},
            }  # fmt: skip
    assert d == t
    (pol,) = d["apps"]["tls"]["automation"]["policies"]
    assert pol["subjects"] == ["203.0.113.10"]
    (iss,) = pol["issuers"]
    assert iss["profile"] == "shortlived" and iss["module"] == "acme"
    dumped = json.dumps(d["apps"]["http"])
    assert '"dial": "127.0.0.1:18080"' in dumped
    assert len(re.findall(r'"dial":', dumped)) == 1


def _match_block(text: str) -> list[str]:
    lines = [ln.strip() for ln in _code(text).splitlines() if ln.strip()]
    start = lines.index("Match User feelings-tunnel")
    return lines[start:]


def test_doc_and_template_sshd_match_block_identical() -> None:
    doc = DOC_VPS.read_text(encoding="utf-8")
    fences = re.findall(r"^```[^\n]*\n(.*?)^```", doc, re.M | re.S)
    blocks = [b for b in fences if "Match User" in b]
    assert len(blocks) == 1
    tmpl = (VPS / "sshd_config-feelings-tunnel.conf").read_text(encoding="utf-8")
    assert _match_block(blocks[0]) == _match_block(tmpl)
    # Никаких ослаблений ни в одном месте.
    for text in (blocks[0], tmpl):
        body = _match_block(text)
        assert "AllowTcpForwarding remote" in body and "PermitOpen none" in body
        assert f"PermitListen 127.0.0.1:{PORT}" in body and "GatewayPorts no" in body
        assert not [ln for ln in body if re.match(r"(?i)(permitlisten|permitopen) any", ln)]


def test_authorized_keys_line_same_everywhere() -> None:
    """Строка ограничений ключа одна и та же: шаблон, задание агенту VPS, вывод
    New-TunnelKey.ps1 (с портом по умолчанию) и docs/LOCAL.md."""
    found: dict[str, list[str]] = {}
    pat = re.compile(r'(restrict,[^\s`]*command="/bin/false")')
    tmpl_lines = [
        ln for ln in _code((VPS / "authorized_keys.example").read_text("utf-8")).splitlines() if ln
    ]
    found["authorized_keys.example"] = [pat.match(ln)[1] for ln in tmpl_lines if pat.match(ln)]  # type: ignore[index]
    found["VPS_TUNNEL_SETUP.md"] = pat.findall(DOC_VPS.read_text("utf-8"))
    found["LOCAL.md"] = pat.findall(DOC_LOCAL.read_text("utf-8"))
    ps = (PC / "New-TunnelKey.ps1").read_text("utf-8-sig")
    m = re.search(r"\[int\]\$TunnelPort = (\d+)", ps)
    assert m and m[1] == PORT
    ps_lines = re.findall(r'^Write-Host "(restrict,.*) \$pub"$', ps, re.M)
    assert len(ps_lines) == 1
    found["New-TunnelKey.ps1"] = [ps_lines[0].replace('`"', '"').replace("$TunnelPort", m[1])]
    for where, lines in found.items():
        assert lines, where
        for ln in lines:
            assert ln == AUTH_OPTS, (where, ln)


# ======================================================================= секреты и IP


_DOC_NETS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8", "2001:db8::/32")
]
_IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])((?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4})(?![\w:])")
_SECRETS = (
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    re.compile(r"sk-or-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI(?!EXAMPLE)[A-Za-z0-9+/]{43}"),
    re.compile(r"SHA256:[A-Za-z0-9+/]{43}"),
)


@pytest.mark.parametrize(
    "path",
    [DOC_VPS, DOC_LOCAL, GEN, *sorted(p for p in TUNNEL.rglob("*") if p.is_file())],
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_no_real_ips_or_tokens(path: Path) -> None:
    text = path.read_text(encoding="utf-8-sig")
    for pattern in _SECRETS:
        assert not pattern.search(text), pattern.pattern
    for ip in _IPV4.findall(text):
        addr = ipaddress.ip_address(ip)
        assert addr.is_unspecified or any(addr in n for n in _DOC_NETS), ip
    for ip in _IPV6.findall(text):
        try:
            addr6 = ipaddress.ip_address(ip)
        except ValueError:
            continue
        assert addr6.is_loopback or addr6.is_unspecified or addr6 in _DOC_NETS[-1], ip


def test_pc_template_has_no_secret_values_by_generator_list() -> None:
    """Пусты все переменные, которые gen_secrets.py генерирует, и все ручные секреты; ни одно
    значение не похоже на секрет (длинная случайная строка)."""
    values = _env_values(PC_EXAMPLE)
    src = GEN.read_text(encoding="utf-8")
    generated = re.findall(r'^\s+"(FEELINGS_[A-Z_]+)": _', src, re.M)
    # 9: + FEELINGS_REDIS_PASSWORD (ревью 5.3, Н-11). Список в шаблоне проверяется ниже поимённо.
    assert len(generated) == 9
    assert "FEELINGS_REDIS_PASSWORD" in generated
    for var in (*generated, "FEELINGS_TELEGRAM_BOT_TOKEN", "OPENROUTER_API_KEY",
                "FEELINGS_ADMIN_TOKEN_SHA256", "FEELINGS_MEMORY_FINGERPRINT_KEYS_OLD"):  # fmt: skip
        assert values.get(var) == "", var
    for var, v in values.items():
        assert len(v) < 32 or v.startswith("anthropic/"), var
        assert not re.fullmatch(r"[A-Za-z0-9_-]{24,}", v), var


# ======================================================================== gen_secrets.py


def _gen(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", "-I", str(GEN), *args], capture_output=True, text=True, check=False
    )


def test_gen_secrets_default_template_unchanged(tmp_path: Path) -> None:
    """Без --example — прежнее поведение: .env из .env.prod.example (те же ключи в том же
    порядке, комментарии шаблона стенда), права 600, ручные переменные перечислены."""
    r = _gen("--dir", str(tmp_path))
    assert r.returncode == 1
    assert "создан .env из .env.prod.example" in r.stdout
    env = tmp_path / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    got = env.read_text(encoding="utf-8").splitlines()
    want = PROD_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert len(got) == len(want)
    for g, w in zip(got, want, strict=True):
        if w.startswith("#") or "=" not in w or w.partition("=")[2].strip():
            assert g == w
        else:
            assert g.partition("=")[0] == w.partition("=")[0]
    assert "VPS_HOST" not in env.read_text(encoding="utf-8")
    for name in ("FEELINGS_DOMAIN", "FEELINGS_TLS", "FEELINGS_TELEGRAM_BOT_TOKEN"):
        assert f"задать вручную: {name}" in r.stdout


def test_gen_secrets_example_ignored_when_env_exists(tmp_path: Path) -> None:
    """Повторный запуск с другим шаблоном не перезаписывает .env и не меняет заданные секреты."""
    assert _gen("--dir", str(tmp_path)).returncode == 1
    before = _env_values(tmp_path / ".env")
    r = _gen("--dir", str(tmp_path), "--example", str(PC_EXAMPLE))
    assert "создан .env" not in r.stdout
    after = _env_values(tmp_path / ".env")
    assert after == before
    assert "VPS_HOST" not in after


def test_gen_secrets_pc_template_idempotent(tmp_path: Path) -> None:
    assert _gen("--dir", str(tmp_path), "--example", str(PC_EXAMPLE)).returncode == 1
    first = (tmp_path / ".env").read_text(encoding="utf-8")
    pw = (tmp_path / "secrets" / "postgres_superuser_password").read_text(encoding="utf-8")
    r = _gen("--dir", str(tmp_path), "--example", str(PC_EXAMPLE))
    assert "заполнено:" not in r.stdout
    assert (tmp_path / ".env").read_text(encoding="utf-8") == first
    assert (tmp_path / "secrets" / "postgres_superuser_password").read_text("utf-8") == pw
    for v in _env_values(tmp_path / ".env").values():
        if len(v) >= 32:
            assert v not in r.stdout + r.stderr


def test_gen_secrets_missing_example_fails_without_env(tmp_path: Path) -> None:
    """Несуществующий шаблон — ненулевой код, .env не создаётся пустым."""
    r = _gen("--dir", str(tmp_path), "--example", str(tmp_path / "нет.example"))
    assert r.returncode != 0
    assert not (tmp_path / ".env").exists()


# ======================================================= подтверждение замечаний A6


_VPS_VARS = (
    "FEELINGS_PUBLIC_HOST",
    "FEELINGS_ACME_DIR",
    "CADDY_HTTP_PORT",
    "CADDY_HTTPS_PORT",
    "systemctl edit caddy",
    "--environ",
    "Environment=",
    "{$",
)


def _paragraphs(text: str) -> list[str]:
    """Абзацы и пункты списков Markdown (вне блоков кода)."""
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    out: list[str] = []
    for block in re.split(r"\n\s*\n", prose):
        out.extend(re.split(r"\n(?=\s*(?:-|\d+\.) )", block))
    return [p for p in out if p.strip()]


def test_local_md_vps_settings_only_via_vps_instruction() -> None:
    """Раунд 2, MAJOR-1 A6 (исправлен единой процедурой, АР-59): LOCAL.md не управляет Caddy на
    VPS переменными окружения и не даёт своих команд для VPS; каждое место LOCAL.md, где VPS
    что-то меняет, отсылает к docs/VPS_TUNNEL_SETUP.md, а названные разделы и шаги там есть.
    ТЗ §9.1 п.3 (HTTPS только через Caddy VPS), §10 (инфраструктура)."""
    local = DOC_LOCAL.read_text(encoding="utf-8")
    vps = DOC_VPS.read_text(encoding="utf-8")
    # 1. Ни переменных Caddy VPS, ни способа их задать.
    found = [v for v in _VPS_VARS if v in local]
    assert not found, found
    # 2. Блоки кода LOCAL.md — только для ПК: команд VPS (sudo, systemctl, caddy, sshd, apt) нет.
    for block in re.findall(r"```[a-z]*\n(.*?)```", local, re.S):
        bad = re.findall(
            r"^\s*(?:sudo|systemctl|caddy|sshd|apt(?:-get)?|useradd|usermod|ufw)\b", block, re.M
        )
        assert not bad, block
    # 3. Каждый абзац о правке VPS ссылается на единую процедуру.
    # (агент VPS как исполнитель; «пришлёт»/«передайте агенту VPS» — передача данных, не правка)
    vps_edit = re.compile(r"/etc/caddy/Caddyfile|\bагент (?:на )?VPS (?!пришл)|;\s+на VPS — ")
    paras = [p for p in _paragraphs(local) if vps_edit.search(p)]
    assert paras, "LOCAL.md не говорит о настройке VPS вовсе — тест устарел"
    for p in paras:
        assert "VPS_TUNNEL_SETUP.md" in p, p
    # 4. Разделы «…» и шаги, на которые LOCAL.md ссылается рядом с VPS_TUNNEL_SETUP.md, существуют.
    headings = re.findall(r"^#{2,3} (.+)$", vps, re.M)
    for p in paras + [p for p in _paragraphs(local) if "VPS_TUNNEL_SETUP" in p]:
        for name in re.findall(r"«([^»]+)»", p):
            if name.startswith(("Если", "Переход", "Откат")):
                assert any(h.startswith(name) for h in headings), (name, headings)
        for step in re.findall(r"шаг (\d+)", p):
            assert any(h.startswith(f"Шаг {step}.") for h in headings), step
    # 5. Команды применения правки, названные в LOCAL.md, — дословно из процедуры VPS.
    for cmd in re.findall(r"`(sudo [^`]+)`", local):
        assert cmd in vps, cmd
    # 6. Справочные копии не выдаются за процедуру.
    assert "**единственная** процедура" in local
    tmpl = (VPS / "Caddyfile").read_text(encoding="utf-8")
    assert "ЕДИНСТВЕННАЯ процедура настройки VPS — docs/VPS_TUNNEL_SETUP.md" in tmpl


def test_start_local_migrations_are_opt_in_with_backup() -> None:
    ps = (PC / "Start-Local.ps1").read_text(encoding="utf-8-sig")
    code = _code(ps)
    assert "run --rm migrate" in code
    # Миграции — только по явному ключу (-Migrate) или подтверждению, и после резервной копии.
    assert re.search(r"\[switch\]\$Migrate\b", code) or "Read-Host" in code
    assert code.index("Backup-Local") < code.index("run --rm migrate")


# ================================================================ раунд 2: новые негативные


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("VPS_SSH_PORT", "0"),
        ("VPS_SSH_PORT", "65536"),
        ("VPS_SSH_PORT", "99999999999999999999"),
        ("VPS_SSH_PORT", "ssh"),
        ("VPS_SSH_PORT", "22a"),
        ("VPS_SSH_PORT", "-22"),
        ("VPS_SSH_PORT", "+22"),
        ("VPS_SSH_PORT", " 22"),
        ("VPS_SSH_PORT", "0x16"),
        ("TUNNEL_REMOTE_PORT", "0"),
        ("TUNNEL_REMOTE_PORT", "65536"),
        ("TUNNEL_REMOTE_PORT", "abc"),
        ("TUNNEL_REMOTE_PORT", "1808O"),
        ("TUNNEL_REMOTE_PORT", "127.0.0.1:18080"),
        ("VPS_HOST", "203.0.113.10 203.0.113.11"),
        ("VPS_HOST", "203.0.113.10\t-g"),
        ("VPS_HOST", "-203.0.113.10"),
        ("VPS_HOST", "-"),
        ("VPS_HOST", "root@203.0.113.11"),
        ("VPS_HOST", "203.0.113.10;id"),
        ("VPS_HOST", "$(id)"),
        ("VPS_HOST", "vps_example"),
        ("TUNNEL_USER", "-feelings-tunnel"),
        ("TUNNEL_USER", "-"),
        ("TUNNEL_USER", "feelings tunnel"),
        ("TUNNEL_USER", "feelings-tunnel@203.0.113.11"),
        ("TUNNEL_USER", "feelings:tunnel"),
        ("TUNNEL_USER", "пользователь"),
        ("TUNNEL_USER", "feelings-tunnel\n-g"),
    ],
)
def test_tunnel_entrypoint_validates_format(tun: dict[str, str], var: str, value: str) -> None:
    """Раунд 2, Н-1: формат значений .env проверяется точкой входа (порт — число 1–65535; хост —
    без пробелов, «@» и начального «-»; пользователь — без начального «-»): код 78, переменная
    названа, ssh не запускается, копии ключа нет. ТЗ §9 (безопасность)."""
    tun[var] = value
    r = _run(tun)
    assert r.returncode == 78, (r.returncode, r.stderr)
    assert var in r.stderr
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()
    assert not (Path(tun["TMPDIR"]) / "id_ed25519").exists()


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("VPS_SSH_PORT", "1"),
        ("VPS_SSH_PORT", "65535"),
        ("TUNNEL_REMOTE_PORT", "1"),
        ("TUNNEL_REMOTE_PORT", "65535"),
        ("VPS_HOST", "2001:db8::10"),
        ("VPS_HOST", "vps-1.example.org"),
        ("TUNNEL_USER", "feelings-tunnel"),
        ("TUNNEL_USER", "tunnel_2.x-"),
    ],
)
def test_tunnel_entrypoint_accepts_boundary_values(
    tun: dict[str, str], var: str, value: str
) -> None:
    """Контроль к проверке формата: граничные допустимые значения проходят, argv — эталонный
    (проверка не отсекает законные настройки)."""
    tun[var] = value
    r = _run(tun)
    assert r.returncode == 0, r.stderr
    assert _args(tun) == _template(tun)
    forwards = [a for a in _args(tun) if a.startswith("127.0.0.1:")]
    assert forwards == [f"127.0.0.1:{tun['TUNNEL_REMOTE_PORT']}:caddy:8080"]


def test_tunnel_destination_after_double_dash(tun: dict[str, str]) -> None:
    """``--`` стоит ровно перед назначением и встречается один раз: опции после него ssh не
    разбирает (второй уровень защиты от значения, похожего на опцию)."""
    assert _run(tun).returncode == 0
    args = _args(tun)
    assert args.count("--") == 1
    assert args[-2:] == ["--", f"{tun['TUNNEL_USER']}@{tun['VPS_HOST']}"]


@pytest.mark.parametrize(
    "content",
    [
        "# 203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE\n",
        "#203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE\n",
        "# первая\n#вторая\n\n",
        "\r\n# комментарий Windows\r\n\r\n",
        "\t\n   \n",
        "203.0.113.10 ssh-ed25519\n",
    ],
)
def test_tunnel_known_hosts_comments_only_refused(tun: dict[str, str], content: str) -> None:
    """Раунд 2, Н-2: known_hosts из одних комментариев/пустых строк (или без ключа) — код 78 и
    понятное сообщение точки входа, ssh не запускается, копии ключа нет."""
    (Path(tun["TUNNEL_KEY_MOUNT"]) / "known_hosts").write_text(content, encoding="utf-8")
    r = _run(tun)
    assert r.returncode == 78, r.stderr
    assert "known_hosts" in r.stderr and "нет строки ключа" in r.stderr
    assert not Path(tun["FAKE_SSH_ARGS"]).exists()
    assert not (Path(tun["TMPDIR"]) / "id_ed25519").exists()


def test_tunnel_known_hosts_comment_plus_key_accepted(tun: dict[str, str]) -> None:
    """Контроль: комментарий над настоящей строкой ssh-keyscan не мешает."""
    (Path(tun["TUNNEL_KEY_MOUNT"]) / "known_hosts").write_text(
        "# VPS, сверено по отпечатку\n203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE\n",
        encoding="utf-8",
    )
    r = _run(tun)
    assert r.returncode == 0, r.stderr
    assert _args(tun) == _template(tun)


def test_gen_secrets_missing_example_exit_2_creates_nothing(tmp_path: Path) -> None:
    """Раунд 2, Н-3: шаблона нет — код 2, без трассировки, в каталоге не появилось ни одного
    файла (ни .env, ни secrets/). CLAUDE.md: секреты — только в .env."""
    r = _gen("--dir", str(tmp_path), "--example", str(tmp_path / "нет.example"))
    assert r.returncode == 2, r.stderr
    assert "Traceback" not in r.stderr and "нет шаблона" in r.stderr
    assert list(tmp_path.iterdir()) == []


def test_gen_secrets_example_is_directory_exit_2(tmp_path: Path) -> None:
    """Шаблон — каталог, а не файл: тот же отказ до создания файлов."""
    tmpl = tmp_path / "tmpl"
    tmpl.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    r = _gen("--dir", str(out), "--example", str(tmpl))
    assert r.returncode == 2, r.stderr
    assert list(out.iterdir()) == []


def test_gen_secrets_missing_example_ok_when_env_exists(tmp_path: Path) -> None:
    """Шаблон нужен только для нового .env: при существующем .env его отсутствие не мешает и
    .env не меняется (повторный запуск после переноса каталога)."""
    # Код 1 — «остались переменные задать вручную» (токен бота и т. п.), не ошибка шаблона.
    assert _gen("--dir", str(tmp_path), "--example", str(PC_EXAMPLE)).returncode == 1
    before = (tmp_path / ".env").read_bytes()
    r = _gen("--dir", str(tmp_path), "--example", str(tmp_path / "нет.example"))
    assert r.returncode == 1, r.stderr
    assert "нет шаблона" not in r.stderr and "задать вручную" in r.stdout
    assert (tmp_path / ".env").read_bytes() == before


# ------------------------------------------------------------ настоящий caddy: bind и цепочка

_TEST_IP = "203.0.113.10"


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _listen_addrs(port: int) -> set[str]:
    """Адреса, на которых слушает TCP-порт (по /proc/net/tcp и tcp6)."""
    found: set[str] = set()
    for name, fam in (("/proc/net/tcp", socket.AF_INET), ("/proc/net/tcp6", socket.AF_INET6)):
        path = Path(name)
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            parts = line.split()
            hexaddr, hexport = parts[1].split(":")
            if parts[3] != "0A" or int(hexport, 16) != port:
                continue
            raw = bytes.fromhex(hexaddr)
            if fam == socket.AF_INET:
                found.add(socket.inet_ntop(fam, raw[::-1]))
            else:
                found.add(
                    socket.inet_ntop(fam, b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4)))
                )
    return found


@contextlib.contextmanager
def _caddy(config: Path, home: Path, *addrs: tuple[str, int]) -> Iterator[None]:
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
        deadline = time.monotonic() + 30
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


needs_real_caddy = pytest.mark.skipif(
    CADDY is None and not os.environ.get("FEELINGS_TEST_REQUIRE_CADDY"),
    reason="нет caddy — запуск не проверен",
)
needs_proc = pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="нет /proc/net/tcp")


def _vps_run_config(
    *, bind: str | None, http_p: int, https_p: int, admin: str | None, acme: str | None = None
) -> str:
    """Справочный Caddyfile VPS для локального запуска: порты свободные, ACME недоступен (сеть
    не нужна) или ``tls internal``; ``bind`` — раскомментирован с заданным адресом."""
    text = (VPS / "Caddyfile").read_text(encoding="utf-8")
    if bind is not None:
        out = text.replace(f"\t# bind {_TEST_IP}\n", f"\tbind {bind}\n")
        assert out != text
        text = out
    for old, new in (("\thttp_port 80\n", f"\thttp_port {http_p}\n"),
                     ("\thttps_port 443\n", f"\thttps_port {https_p}\n")):  # fmt: skip
        assert old in text
        text = text.replace(old, new)
    if admin is not None:
        text = text.replace("\n{\n", f"\n{{\n\tadmin {admin}\n", 1)
    if acme == "internal":
        out = re.sub(r"\n\ttls \{\n.*?\n\t\}\n", "\n\ttls internal\n", text, count=1, flags=re.S)
        assert out != text
        text = out.replace("\n{\n", "\n{\n\tskip_install_trust\n", 1)
    else:
        text = re.sub(r"(\n\t\t\tdir )\S+", r"\1https://127.0.0.1:9/directory", text, count=1)
    return text


@needs_real_caddy
@needs_proc
@pytest.mark.parametrize("bound", ["127.0.0.3", "127.0.0.7"])
def test_vps_caddy_bind_listens_only_given_address(tmp_path: Path, bound: str) -> None:
    """Раунд 2 (bind, АР-59): с ``bind <адрес>`` настоящий Caddy слушает 80/443 (здесь —
    свободные порты) только на этом адресе: ни 0.0.0.0, ни ``::``, в том числе у автоматической
    переадресации HTTP→HTTPS; на 127.0.0.1 те же порты закрыты; HTTP на заданном адресе — это
    переадресация на https, а не прокси. Админ-интерфейс — только 127.0.0.1. ТЗ §9.1 п.3."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    http_p, https_p, admin_p = _free_port(), _free_port(), _free_port()
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(
        _vps_run_config(bind=bound, http_p=http_p, https_p=https_p, admin=f"127.0.0.1:{admin_p}"),
        encoding="utf-8",
    )
    with _caddy(cfg, tmp_path, (bound, http_p), (bound, https_p), ("127.0.0.1", admin_p)):
        for port in (http_p, https_p):
            assert _listen_addrs(port) == {bound}, (port, _listen_addrs(port))
            with socket.socket() as s:
                s.settimeout(1)
                assert s.connect_ex(("127.0.0.1", port)) != 0, port
        assert _listen_addrs(admin_p) == {"127.0.0.1"}
        conn = http.client.HTTPConnection(bound, http_p, timeout=10)
        conn.request("GET", "/api/v1/health", headers={"Host": _TEST_IP})
        resp = conn.getresponse()
        assert resp.status in (301, 302, 307, 308), resp.status
        assert resp.getheader("Location", "").startswith(f"https://{_TEST_IP}")
        conn.close()


@needs_real_caddy
@needs_proc
def test_vps_caddy_without_bind_is_wildcard_control(tmp_path: Path) -> None:
    """Контроль к тесту bind: без ``bind`` тот же Caddy слушает на всех адресах — значит,
    проверка по /proc действительно различает wildcard и отдельный адрес."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    http_p, https_p, admin_p = _free_port(), _free_port(), _free_port()
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(
        _vps_run_config(bind=None, http_p=http_p, https_p=https_p, admin=f"127.0.0.1:{admin_p}"),
        encoding="utf-8",
    )
    with _caddy(cfg, tmp_path, ("127.0.0.1", http_p), ("127.0.0.1", https_p)):
        for port in (http_p, https_p):
            assert _listen_addrs(port) & {"0.0.0.0", "::"}, _listen_addrs(port)  # noqa: S104


@needs_real_caddy
@needs_proc
def test_vps_caddy_default_admin_only_loopback(tmp_path: Path) -> None:
    """Справочный Caddyfile VPS не задаёт ``admin`` — действует умолчание Caddy. Проверяем
    именно его (без подмены): админ-интерфейс 2019 слушает только loopback, не wildcard
    (VPS_TUNNEL_SETUP.md, шаг 4: «только 127.0.0.1:2019 (или [::1]:2019)»)."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    tmpl = _code((VPS / "Caddyfile").read_text(encoding="utf-8"))
    assert not re.search(r"^\s*admin\b", tmpl, re.M)
    assert not re.search(r"^\s*admin\b", _code(_doc_caddyfile()), re.M)
    if _listen_addrs(2019):
        pytest.skip("порт 2019 занят другим процессом")
    http_p, https_p = _free_port(), _free_port()
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(
        _vps_run_config(bind="127.0.0.3", http_p=http_p, https_p=https_p, admin=None),
        encoding="utf-8",
    )
    with _caddy(cfg, tmp_path, ("127.0.0.3", https_p)):
        deadline = time.monotonic() + 10
        while not _listen_addrs(2019) and time.monotonic() < deadline:
            time.sleep(0.1)
        addrs = _listen_addrs(2019)
        assert addrs, "админ-интерфейс не поднялся"
        assert addrs <= {"127.0.0.1", "::1"}, addrs


class _Echo(BaseHTTPRequestHandler):
    """Подставной API: возвращает заголовки, которые до него дошли."""

    def do_GET(self) -> None:
        body = json.dumps({k.lower(): v for k, v in self.headers.items()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


_SPOOF = {
    "X-Forwarded-Proto": "http",
    "X-Forwarded-For": "10.66.0.1, 192.0.2.66",
    "X-Forwarded-Host": "evil.example",
}


@contextlib.contextmanager
def _chain(tmp_path: Path) -> Iterator[tuple[int, int, int]]:
    """Цепочка как в продуктиве, на одном хосте: Caddy VPS (справочный Caddyfile, ``tls
    internal`` вместо ACME) → «туннель» (127.0.0.1:порт) → Caddy ПК (итог caddy-http.sh из
    Caddyfile стенда) → подставной API. Возвращает (http VPS, https VPS, порт ПК)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        pc_p, http_p, https_p = _free_port(), _free_port(), _free_port()
        pc_out = tmp_path / "pc.Caddyfile"
        r = _caddy_http(DEPLOY / "Caddyfile", pc_out)
        assert r.returncode == 0, r.stderr
        pc = pc_out.read_text(encoding="utf-8")
        assert "trusted_proxies static private_ranges" in pc
        pc = pc.replace("http://:8080 {", f"http://:{pc_p} {{\n\tbind 127.0.0.1")
        pc = pc.replace("api:8000", f"127.0.0.1:{srv.server_address[1]}")
        pc = pc.replace("\n{\n", "\n{\n\tadmin off\n", 1)
        (tmp_path / "pc").mkdir()
        (tmp_path / "pc" / "Caddyfile").write_text(pc, encoding="utf-8")
        vps = _vps_run_config(
            bind="127.0.0.1", http_p=http_p, https_p=https_p, admin="off", acme="internal"
        )
        vps = vps.replace("reverse_proxy 127.0.0.1:18080", f"reverse_proxy 127.0.0.1:{pc_p}")
        assert f"reverse_proxy 127.0.0.1:{pc_p}" in vps
        (tmp_path / "vps").mkdir()
        (tmp_path / "vps" / "Caddyfile").write_text(vps, encoding="utf-8")
        with (
            _caddy(tmp_path / "pc" / "Caddyfile", tmp_path / "pc", ("127.0.0.1", pc_p)),
            _caddy(tmp_path / "vps" / "Caddyfile", tmp_path / "vps", ("127.0.0.1", https_p)),
        ):
            yield http_p, https_p, pc_p
    finally:
        srv.shutdown()
        srv.server_close()


def _https_get(port: int, headers: dict[str, str], source: str) -> tuple[int, dict[str, str]]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # сертификат tls internal; проверяется не TLS, а заголовки
    deadline = time.monotonic() + 20
    while True:
        conn = http.client.HTTPSConnection(
            "127.0.0.1", port, timeout=10, context=ctx, source_address=(source, 0)
        )
        try:
            conn.request("GET", "/api/v1/echo", headers={"Host": _TEST_IP, **headers})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, (json.loads(body) if resp.status == 200 else {})
        except (ssl.SSLError, ConnectionError):
            # Caddy выпускает сертификат tls internal асинхронно после старта.
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)
        finally:
            conn.close()


@needs_real_caddy
def test_forwarded_headers_spoofed_by_client_do_not_pass_chain(tmp_path: Path) -> None:
    """Раунд 2 (trusted_proxies на Caddy ПК, MINOR-6 A6): клиент из интернета подделывает
    X-Forwarded-Proto/For/Host. Caddy VPS им не доверяет и ставит свои значения; Caddy ПК доверяет
    только им (адрес туннеля — loopback). API видит https, настоящий адрес клиента и Host VPS;
    поддельных значений нет нигде в цепочке заголовков. ТЗ §9.1 п.3."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    client = "127.0.0.5"  # «адрес клиента в интернете»; VPS и ПК — 127.0.0.1
    with _chain(tmp_path) as (_http_p, https_p, _pc_p):
        status, got = _https_get(https_p, _SPOOF, client)
        assert status == 200
        assert got["x-forwarded-proto"] == "https"
        xff = [a.strip() for a in got["x-forwarded-for"].split(",")]
        assert xff[0] == client, xff
        assert not {"10.66.0.1", "192.0.2.66"} & set(xff), xff
        assert set(xff) <= {client, "127.0.0.1"}, xff
        assert got["x-forwarded-host"] == _TEST_IP
        assert "evil.example" not in json.dumps(got)
        # Без подделки — то же самое (контроль: подделка ничего не меняет).
        status2, plain = _https_get(https_p, {}, client)
        assert status2 == 200
        assert plain["x-forwarded-proto"] == got["x-forwarded-proto"]
        assert plain["x-forwarded-for"] == got["x-forwarded-for"]


@needs_real_caddy
def test_plain_http_on_vps_with_spoofed_proto_is_redirected_not_proxied(tmp_path: Path) -> None:
    """HTTP на VPS с поддельным ``X-Forwarded-Proto: https`` до API не доходит: Caddy VPS
    отвечает переадресацией на https (ТЗ §9.1 п.3 — передача только по HTTPS)."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _chain(tmp_path) as (http_p, https_p, _pc_p):
        _https_get(https_p, {}, "127.0.0.1")  # дождаться сертификата и готовности цепочки
        conn = http.client.HTTPConnection("127.0.0.1", http_p, timeout=10)
        conn.request(
            "GET",
            "/api/v1/echo",
            headers={"Host": _TEST_IP, "X-Forwarded-Proto": "https", "X-Forwarded-For": "10.0.0.9"},
        )
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status in (301, 302, 307, 308), resp.status
        assert resp.getheader("Location", "").startswith(f"https://{_TEST_IP}")
        assert b"x-forwarded" not in body.lower()

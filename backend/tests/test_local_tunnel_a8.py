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
  ``gen_secrets.py`` с ``--example`` и без него.

Данные выдуманные. ТЗ: раздел 9 (безопасность, секреты), 10 (инфраструктура), ФТ-25/26
(хранение и защита данных), DECISIONS АР-33/АР-45 (staging)."""

# ruff: noqa: S603, S607, S108
# Фиксированные команды теста (sh, ssh, docker, python3, caddy) с аргументами из теста.

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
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
    """``caddy adapt`` текста из задания агенту VPS (IP подставлен, staging) и шаблона с теми же
    значениями переменных дают одинаковый JSON (кроме явных http_port/https_port шаблона)."""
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
    t = adapt(
        VPS / "Caddyfile",
        {
            "FEELINGS_PUBLIC_HOST": "203.0.113.10",
            "FEELINGS_ACME_DIR": "https://acme-staging-v02.api.letsencrypt.org/directory",
        },
    )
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
    assert len(generated) == 8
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


# ============================================== подтверждение замечаний A6 (строгий xfail)


@pytest.mark.xfail(
    strict=True,
    reason="MAJOR-1 (A6, local-tunnel-review-r1) исправлен иначе: переменных окружения у Caddy "
    "на VPS больше нет нигде (LOCAL.md, VPS_TUNNEL_SETUP.md, шаблон), поэтому `assert wanted` "
    "ложно и тест по смыслу неприменим — ждёт переписывания A8 (решение A0, раунд 1). Замена "
    "проверки: test_local_tunnel.py::test_vps_caddy_has_no_environment_variables, "
    "test_vps_template_is_doc_caddyfile",
)
def test_local_md_vps_variables_exist_in_vps_instruction_caddyfile() -> None:
    """Каждая переменная Caddy, которую LOCAL.md велит задать на VPS, должна действовать в
    Caddyfile, который агент VPS ставит буквально по docs/VPS_TUNNEL_SETUP.md."""
    local = DOC_LOCAL.read_text(encoding="utf-8")
    wanted = {
        v
        for v in (
            "FEELINGS_PUBLIC_HOST",
            "FEELINGS_ACME_DIR",
            "CADDY_HTTP_PORT",
            "CADDY_HTTPS_PORT",
        )
        if v in local
    }
    assert wanted
    doc = _doc_caddyfile()
    missing = sorted(v for v in wanted if "{$" + v not in doc)
    assert not missing, missing


def test_start_local_migrations_are_opt_in_with_backup() -> None:
    ps = (PC / "Start-Local.ps1").read_text(encoding="utf-8-sig")
    code = _code(ps)
    assert "run --rm migrate" in code
    # Миграции — только по явному ключу (-Migrate) или подтверждению, и после резервной копии.
    assert re.search(r"\[switch\]\$Migrate\b", code) or "Read-Host" in code
    assert code.index("Backup-Local") < code.index("run --rm migrate")

"""Запуск на ПК оператора с выходом в сеть через обратный SSH-туннель на VPS (docs/LOCAL.md).

Статические проверки набора ``infra/tunnel/`` в духе ``test_deploy_a8.py`` — без Docker-демона,
без сети и без VPS:

- дополнение compose для ПК: Caddy опубликован только на 127.0.0.1, у туннеля нет портов и нет
  доступа к сети БД, ключ — каталог вне репозитория только для чтения; ``docker compose config``
  (если есть CLI) — объединённый комплект: порты только у Caddy и только на 127.0.0.1, отказ без
  каждой переменной туннеля, файл-секрет суперпользователя — в ``infra/tunnel/pc/secrets``;
- туннель (настоящий ``sh`` и подставной ``ssh``): обратный порт только на 127.0.0.1 VPS, строгая
  проверка ключа сервера по known_hosts, ExitOnForwardFailure, ServerAlive*; без ключа — код 78;
- ``caddy-http.sh``: Caddyfile стенда меняется ровно в двух строках, иначе отказ;
- VPS: строка authorized_keys (restrict, permitlisten), блок sshd Match, Caddyfile проксирует
  только на loopback, issuer acme с профилем shortlived, журнал ошибок отфильтрован;
- шаблон ``.env`` для ПК без значений секретов и в ``.gitignore``; ``gen_secrets.py --example``;
- в файлах набора нет токенов, приватных ключей и настоящих IP (только 203.0.113.0/24 и др.
  документационные диапазоны и 127.0.0.1).

Данные выдуманные."""

# ruff: noqa: S603, S607, S108
# Фиксированные команды теста (sh, git, docker, python3, caddy) с аргументами из теста.

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import stat
import subprocess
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
CADDY = shutil.which("caddy")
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
    assert set(pc_compose["services"]) == {"caddy", "tunnel"}
    assert set(pc_compose) == {"name", "services"}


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
    assert args[-1] == "feelings-tunnel@203.0.113.10"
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


def test_caddy_http_changes_exactly_two_lines(tmp_path: Path) -> None:
    prod = (DEPLOY / "Caddyfile").read_text(encoding="utf-8").splitlines()
    r = _caddy_http(DEPLOY / "Caddyfile", tmp_path / "out")
    assert r.returncode == 0, r.stderr
    out = (tmp_path / "out").read_text(encoding="utf-8").splitlines()
    i = prod.index("{$FEELINGS_DOMAIN} {")
    expected = [
        *prod[:i],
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
    ],
)
def test_caddy_http_refuses_changed_stand_caddyfile(tmp_path: Path, mutate) -> None:  # type: ignore[no-untyped-def]
    src = tmp_path / "Caddyfile"
    src.write_text(mutate((DEPLOY / "Caddyfile").read_text(encoding="utf-8")), encoding="utf-8")
    r = _caddy_http(src, tmp_path / "out")
    assert r.returncode == 78
    assert "caddy-http.sh" in r.stderr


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


@pytest.fixture(scope="module")
def vps_caddy() -> str:
    return (VPS / "Caddyfile").read_text(encoding="utf-8")


def test_vps_caddy_proxies_only_to_loopback(vps_caddy: str) -> None:
    code = _code(vps_caddy)
    upstreams = re.findall(r"^\s*reverse_proxy\s+(\S+)", code, re.M)
    assert upstreams == ["127.0.0.1:{$TUNNEL_REMOTE_PORT:18080}"]
    for up in upstreams:
        host = up.rsplit(":", 2)[0] if up.startswith("[") else up.split(":", 1)[0]
        assert host in {"127.0.0.1", "localhost", "[::1]"}, up
    # Никаких других источников ответа: файлы и прочие прокси на VPS не раздаются.
    assert not re.search(r"^\s*(file_server|root|php_fastcgi|forward_proxy)\b", code, re.M)


def test_vps_caddy_ip_certificate_shortlived(vps_caddy: str) -> None:
    code = _code(vps_caddy)
    m = re.search(r"issuer acme \{\n(?P<body>.*?)\n\t\t\}\n", code, re.S)
    assert m, "issuer acme обязателен: для IP Caddy без него выдаёт свой сертификат"
    body = [ln.split() for ln in m["body"].splitlines() if ln.strip()]
    keys = [ln[0] for ln in body]
    assert ["profile", "shortlived"] in body
    # Каталог ACME у issuer acme — `dir` (подкоманды `ca` у него нет: caddy adapt отвергает).
    assert "dir" in keys and "ca" not in keys
    assert "{$FEELINGS_ACME_DIR:https://acme-v02.api.letsencrypt.org/directory}" in m["body"]
    assert re.search(r"^\{\$FEELINGS_PUBLIC_HOST\} \{$", code, re.M)


def test_vps_caddy_log_filtered_like_stand(vps_caddy: str) -> None:
    """Журнал ошибок VPS (502 при выключенном ПК) — без адреса и заголовков запроса, как у
    стенда; журнала доступа нет."""
    code = _code(vps_caddy)
    prod = _code((DEPLOY / "Caddyfile").read_text(encoding="utf-8"))

    def log_block(text: str) -> str:
        start = text.index("log default {")
        return text[start : text.index("\n\t}\n", start)]

    assert log_block(code) == log_block(prod)
    site = code[code.index("{$FEELINGS_PUBLIC_HOST} {") :]
    assert not re.search(r"^\s*log(\s|$)", site, re.M)


@pytest.mark.skipif(CADDY is None, reason="нет caddy — проверка только статически")
@pytest.mark.parametrize(
    "acme_dir", [None, "https://acme-staging-v02.api.letsencrypt.org/directory"]
)
def test_vps_caddy_adapts(tmp_path: Path, acme_dir: str | None) -> None:
    import json

    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
           "FEELINGS_PUBLIC_HOST": "203.0.113.10"}  # fmt: skip
    if acme_dir:
        env["FEELINGS_ACME_DIR"] = acme_dir
    r = subprocess.run(
        [CADDY or "caddy", "adapt", "--config", str(VPS / "Caddyfile"), "--adapter", "caddyfile"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    cfg = json.loads(r.stdout)
    (policy,) = cfg["apps"]["tls"]["automation"]["policies"]
    assert policy["subjects"] == ["203.0.113.10"]
    (issuer,) = policy["issuers"]
    assert issuer["module"] == "acme" and issuer["profile"] == "shortlived"
    assert issuer["ca"] == (acme_dir or "https://acme-v02.api.letsencrypt.org/directory")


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

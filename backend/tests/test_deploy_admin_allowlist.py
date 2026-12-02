"""Ревью безопасности 5.3, MINOR-2 (A7): админ-API и admin.html — только со списка адресов.

ТЗ §9.1 (защита данных), АР-39 (админ-API базы знаний), АР-52 (admin.html); docs/ADMIN.md §7.

Проверяется:
- статически: в Caddyfile стенда первый обработчик сайта — отказ 404 для ``/api/v1/admin…`` и
  ``/admin.html`` вне ``FEELINGS_ADMIN_ALLOW_IPS``; по умолчанию (пусто) — закрыто для всех;
  переменная доходит до Caddy (compose стенда и, через него, ПК) и пуста в обоих шаблонах;
- ``caddy adapt``: тот же порядок маршрутов в итоговой настройке (Caddy сортирует ``handle``, а
  именованный сопоставитель должен остаться первым) — для стенда и для ПК (итог caddy-http.sh);
- настоящим Caddy (``FEELINGS_TEST_CADDY``; в CI обязателен): стенд — закрыто по умолчанию,
  обходы пути (регистр, ``%61``, ``//``, ``..``, ``%2F``) не проходят, чужой X-Forwarded-For не
  учитывается, разрешённый адрес проходит, остальное API и Mini App не задеты; ПК — цепочка
  Caddy VPS → «туннель» → Caddy ПК: решает адрес клиента в интернете, подделка X-Forwarded-For
  клиентом не помогает.

Ограничения частоты попыток в стандартном Caddy нет (модуль rate_limit сторонний) — проверять
нечего; альтернатива описана в docs/ADMIN.md §7. Сеть не используется, данные выдуманные."""

# ruff: noqa: S603, S607
# Фиксированные команды теста (caddy, sh) с аргументами из теста.

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from tests.test_local_tunnel_a8 import _vps_run_config

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "deploy"
CADDYFILE = DEPLOY / "Caddyfile"
PROD_COMPOSE = DEPLOY / "docker-compose.prod.yml"
PC = ROOT / "infra" / "tunnel" / "pc"
CADDY_HTTP = PC / "caddy-http.sh"
EXAMPLES = (DEPLOY / ".env.prod.example", PC / ".env.pc.example")
VAR = "FEELINGS_ADMIN_ALLOW_IPS"
CADDY = os.environ.get("FEELINGS_TEST_CADDY") or shutil.which("caddy")
needs_caddy = pytest.mark.skipif(
    CADDY is None and not os.environ.get("FEELINGS_TEST_REQUIRE_CADDY"),
    reason="нет caddy — проверка только статически",
)
_TEST_IP = "203.0.113.10"

# Пути админки, которые Caddy обязан закрыть, в том числе попытки обхода сопоставления пути.
# Каждый из них uvicorn/Starlette после декодирования привёл бы к маршруту /api/v1/admin/….
ADMIN_PATHS = (
    "/api/v1/admin/kb/documents",
    "/api/v1/admin/kb/documents/00000000-0000-4000-8000-000000000001",
    "/api/v1/admin",
    "/api/v1/admin/",
    "/api/v1/ADMIN/kb/documents",
    "/api/v1/%61dmin/kb/documents",
    "/api/v1/admin%2Fkb/documents",
    "/api/v1//admin/kb/documents",
    "/api/v1/./admin/kb/documents",
    "/api/v1/x/../admin/kb/documents",
    "/admin.html",
    "/ADMIN.HTML",
    "/%61dmin.html",
    "//admin.html",
)
OPEN_PATHS = ("/api/v1/health", "/api/v1/chat/messages", "/api/v1/administrator")


def _code(text: str) -> str:
    return "\n".join(line.split("#", 1)[0].rstrip() for line in text.splitlines())


def _env_values(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


# =========================================================================== статически


def test_caddyfile_admin_denied_first_and_closed_by_default() -> None:
    code = _code(CADDYFILE.read_text(encoding="utf-8"))
    site = code[code.index("{$FEELINGS_DOMAIN} {") :]
    m = re.search(r"@admin_denied \{\n(.*?)\n\t\}", site, re.S)
    assert m, "нет сопоставителя @admin_denied"
    body = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()]
    assert body == [
        "path /api/v1/admin /api/v1/admin/* /admin.html",
        "not client_ip {$FEELINGS_ADMIN_ALLOW_IPS}",
    ]
    # Значения по умолчанию у переменной нет: пусто — закрыто для всех.
    assert "{$FEELINGS_ADMIN_ALLOW_IPS:" not in code
    handles = re.findall(r"^\thandle( \S+)? \{", site, re.M)
    assert handles[0] == " @admin_denied", handles
    deny = site[site.index("handle @admin_denied {") :]
    assert deny.split("}", 1)[0].split("\n")[1].strip() == "respond 404"
    # Доверенных прокси у стенда нет: client_ip = адрес соединения, X-Forwarded-For не в счёт.
    assert "trusted_proxies" not in code


def test_compose_passes_allowlist_to_caddy_only() -> None:
    compose = yaml.safe_load(PROD_COMPOSE.read_text(encoding="utf-8"))
    users = {n for n, s in compose["services"].items() if VAR in (s.get("environment") or {})}
    assert users == {"caddy"}
    assert compose["services"]["caddy"]["environment"][VAR] == "${FEELINGS_ADMIN_ALLOW_IPS:-}"
    # ПК: дополнение не переопределяет окружение Caddy — переменная та же.
    pc = (PC / "docker-compose.tunnel.yml").read_text(encoding="utf-8")
    assert VAR not in _code(pc)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_templates_keep_admin_closed(path: Path) -> None:
    values = _env_values(path)
    assert values.get(VAR) == "", path


# =========================================================================== caddy adapt


def _adapt(text: str, tmp_path: Path, allow: str) -> list[dict]:
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(text, encoding="utf-8")
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FEELINGS_DOMAIN": "feelings.example.test",
        "FEELINGS_TLS": "internal",
        VAR: allow,
    }
    r = subprocess.run(
        [CADDY or "caddy", "adapt", "--config", str(cfg), "--adapter", "caddyfile"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    routes = json.loads(r.stdout)["apps"]["http"]["servers"]["srv0"]["routes"]
    # Стенд: сайт по имени хоста — маршруты вложены в subroute; ПК (http://:8080) — без вложения.
    if len(routes) == 1 and routes[0].get("match", [{}])[0].get("host"):
        return list(routes[0]["handle"][0]["routes"])
    return list(routes)


def _pc_caddyfile(tmp_path: Path) -> str:
    out = tmp_path / "pc.Caddyfile"
    r = subprocess.run(["sh", str(CADDY_HTTP), str(CADDYFILE), str(out)],
                       capture_output=True, text=True, check=False)  # fmt: skip
    assert r.returncode == 0, r.stderr
    return out.read_text(encoding="utf-8")


@needs_caddy
@pytest.mark.parametrize("variant", ["stand", "pc"])
@pytest.mark.parametrize("allow", ["", "203.0.113.7/32 198.51.100.0/24", "private_ranges"])
def test_adapted_first_route_is_admin_deny(tmp_path: Path, variant: str, allow: str) -> None:
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    text = CADDYFILE.read_text(encoding="utf-8") if variant == "stand" else _pc_caddyfile(tmp_path)
    cfg = tmp_path / "adapt"
    cfg.mkdir()
    routes = _adapt(text, cfg, allow)
    # Маршруты выполняются по порядку. До отказа — только заголовки и сжатие (не конечные);
    # первый маршрут с условием — отказ админке, раньше него нет ни прокси, ни раздачи файлов.
    i = next(n for n, rt in enumerate(routes) if rt.get("match"))
    for rt in routes[:i]:
        assert {h["handler"] for h in rt["handle"]} <= {"headers", "encode"}, rt
    first = routes[i]
    match = first["match"][0]
    assert sorted(match["path"]) == ["/admin.html", "/api/v1/admin", "/api/v1/admin/*"]
    ranges = match["not"][0]["client_ip"].get("ranges", [])
    assert bool(ranges) == bool(allow)
    if allow == "private_ranges":
        assert "10.0.0.0/8" in ranges
    inner = first["handle"][0]["routes"]
    assert inner == [{"handle": [{"handler": "static_response", "status_code": 404}]}]
    # Прокси на API — только в маршрутах после отказа.
    assert "reverse_proxy" in json.dumps(routes[i + 1 :])


# =========================================================================== настоящий Caddy


class _Api(BaseHTTPRequestHandler):
    """Подставной API: отмечает каждый дошедший запрос (метод и путь)."""

    seen: list[tuple[str, str]]

    def _answer(self) -> None:
        self.server.seen.append((self.command, self.path))  # type: ignore[attr-defined]
        body = json.dumps({k.lower(): v for k, v in self.headers.items()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *_: object) -> None:
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def _api() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    srv.seen = []  # type: ignore[attr-defined]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def _caddy(config: Path, home: Path, allow: str, *addrs: tuple[str, int]) -> Iterator[None]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CONFIG_HOME": str(home / "config"),
        VAR: allow,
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


def _stand_run_config(tmp_path: Path, port: int, api_port: int) -> Path:
    """Caddyfile стенда для запуска без сети: тот же сайт, но по HTTP на 127.0.0.1:порт (без
    строки tls), API — подставной, Mini App — временный каталог с index.html и admin.html."""
    text = CADDYFILE.read_text(encoding="utf-8")
    for old, new in (
        ("{$FEELINGS_DOMAIN} {", f"http://:{port} {{\n\tbind 127.0.0.1"),
        ("\ttls {$FEELINGS_TLS}\n", ""),
        ("root * /srv/www", f"root * {tmp_path / 'www'}"),
        ("\n{\n", "\n{\n\tadmin off\n"),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    text = text.replace("api:8000", f"127.0.0.1:{api_port}")
    assert "api:8000" not in text
    www = tmp_path / "www"
    www.mkdir()
    (www / "index.html").write_text("<!doctype html><title>mini-app</title>", encoding="utf-8")
    (www / "admin.html").write_text("<!doctype html><title>admin-page</title>", encoding="utf-8")
    cfg = tmp_path / "Caddyfile.run"
    cfg.write_text(text, encoding="utf-8")
    return cfg


def _http(
    port: int, path: str, *, method: str = "GET", source: str = "127.0.0.1",
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:  # fmt: skip
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10, source_address=(source, 0))
    try:
        conn.request(method, path, headers={"Host": "feelings.example.test", **(headers or {})})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


@needs_caddy
def test_stand_admin_closed_by_default_and_bypasses_fail(tmp_path: Path) -> None:
    """Пусто — админка закрыта для всех, в том числе для 127.0.0.1; обходы пути не помогают; до
    API такие запросы не доходят. Остальное API и Mini App работают."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _api() as api:
        port = _free_port()
        cfg = _stand_run_config(tmp_path, port, api.server_address[1])
        with _caddy(cfg, tmp_path, "", ("127.0.0.1", port)):
            for path in ADMIN_PATHS:
                for method in ("GET", "POST", "DELETE"):
                    status, body = _http(port, path, method=method)
                    assert status == 404, (method, path, status)
                    assert b"admin-page" not in body, path
            assert api.seen == []  # type: ignore[attr-defined]
            for path in OPEN_PATHS:
                assert _http(port, path)[0] == 200, path
            status, body = _http(port, "/")
            assert status == 200 and b"mini-app" in body
            assert len(api.seen) == len(OPEN_PATHS)  # type: ignore[attr-defined]


@needs_caddy
def test_stand_allowlist_admits_only_listed_address(tmp_path: Path) -> None:
    """Разрешён 127.0.0.2: с него админка открыта (API и страница); с 127.0.0.1 — 404, в том
    числе с поддельным X-Forwarded-For разрешённого адреса (стенд прокси не доверяет)."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _api() as api:
        port = _free_port()
        cfg = _stand_run_config(tmp_path, port, api.server_address[1])
        with _caddy(cfg, tmp_path, "127.0.0.2/32 198.51.100.0/24", ("127.0.0.1", port)):
            status, _ = _http(port, "/api/v1/admin/kb/documents", source="127.0.0.2")
            assert status == 200
            status, body = _http(port, "/admin.html", source="127.0.0.2")
            assert status == 200 and b"admin-page" in body
            assert api.seen == [("GET", "/api/v1/admin/kb/documents")]  # type: ignore[attr-defined]
            for spoof in ("127.0.0.2", "198.51.100.7", "127.0.0.2, 198.51.100.7"):
                for path in ("/api/v1/admin/kb/documents", "/admin.html"):
                    status, _ = _http(
                        port, path, headers={"X-Forwarded-For": spoof, "X-Real-IP": spoof}
                    )
                    assert status == 404, (spoof, path)
            assert len(api.seen) == 1  # type: ignore[attr-defined]


# --- ПК: Caddy VPS → «туннель» → Caddy ПК (итог caddy-http.sh) → подставной API


def _https(
    port: int, path: str, source: str, headers: dict[str, str] | None = None
) -> tuple[int, bytes]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # сертификат tls internal; проверяется не TLS, а доступ
    deadline = time.monotonic() + 20
    while True:
        conn = http.client.HTTPSConnection(
            "127.0.0.1", port, timeout=10, context=ctx, source_address=(source, 0)
        )
        try:
            conn.request("GET", path, headers={"Host": _TEST_IP, **(headers or {})})
            resp = conn.getresponse()
            return resp.status, resp.read()
        except (ssl.SSLError, ConnectionError):
            if time.monotonic() > deadline:  # Caddy выпускает сертификат асинхронно
                raise
            time.sleep(0.2)
        finally:
            conn.close()


@contextlib.contextmanager
def _pc_chain(tmp_path: Path, allow: str) -> Iterator[tuple[int, ThreadingHTTPServer]]:
    with _api() as api:
        pc_p, http_p, https_p = _free_port(), _free_port(), _free_port()
        pc = _pc_caddyfile(tmp_path)
        assert "trusted_proxies static private_ranges" in pc
        pc = pc.replace("http://:8080 {", f"http://:{pc_p} {{\n\tbind 127.0.0.1")
        pc = pc.replace("api:8000", f"127.0.0.1:{api.server_address[1]}")
        pc = pc.replace("\n{\n", "\n{\n\tadmin off\n", 1)
        (tmp_path / "pc").mkdir()
        (tmp_path / "pc" / "Caddyfile").write_text(pc, encoding="utf-8")
        vps = _vps_run_config(
            bind="127.0.0.1", http_p=http_p, https_p=https_p, admin="off", acme="internal"
        )
        vps = vps.replace("reverse_proxy 127.0.0.1:18080", f"reverse_proxy 127.0.0.1:{pc_p}")
        (tmp_path / "vps").mkdir()
        (tmp_path / "vps" / "Caddyfile").write_text(vps, encoding="utf-8")
        with (
            _caddy(tmp_path / "pc" / "Caddyfile", tmp_path / "pc", allow, ("127.0.0.1", pc_p)),
            _caddy(tmp_path / "vps" / "Caddyfile", tmp_path / "vps", "", ("127.0.0.1", https_p)),
        ):
            yield https_p, api


@needs_caddy
def test_pc_chain_decides_by_internet_client_address(tmp_path: Path) -> None:
    """ПК: разрешён «внешний» адрес 127.0.0.5. Через VPS он проходит; 127.0.0.6 — 404, и с
    поддельным X-Forwarded-For (Caddy VPS ставит адрес сам, Caddy ПК верит только ему)."""
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _pc_chain(tmp_path, "127.0.0.5/32") as (https_p, api):
        assert _https(https_p, "/api/v1/admin/kb/documents", "127.0.0.5")[0] == 200
        assert _https(https_p, "/api/v1/health", "127.0.0.6")[0] == 200
        before = len(api.seen)  # type: ignore[attr-defined]
        for path in ("/api/v1/admin/kb/documents", "/api/v1/%61dmin/kb/documents"):
            assert _https(https_p, path, "127.0.0.6")[0] == 404, path
            spoof = {"X-Forwarded-For": "127.0.0.5", "X-Real-IP": "127.0.0.5"}
            assert _https(https_p, path, "127.0.0.6", spoof)[0] == 404, path
        assert len(api.seen) == before  # type: ignore[attr-defined]


@needs_caddy
def test_pc_chain_closed_by_default(tmp_path: Path) -> None:
    assert CADDY, "FEELINGS_TEST_CADDY не задан, а caddy обязателен"
    with _pc_chain(tmp_path, "") as (https_p, api):
        assert _https(https_p, "/api/v1/health", "127.0.0.5")[0] == 200
        for path in ("/api/v1/admin/kb/documents", "/api/v1/admin", "/admin.html"):
            assert _https(https_p, path, "127.0.0.5")[0] == 404, path
        assert api.seen == [("GET", "/api/v1/health")]  # type: ignore[attr-defined]

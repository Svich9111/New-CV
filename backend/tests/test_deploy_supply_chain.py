"""Ревью безопасности 5.3, MINOR-9 (A7): цепочка поставки — образы, зависимости, секреты.

ТЗ §9.1; Б-82; docs/DEPLOY.md §6 («Обновление базовых образов и проверка зависимостей»).

Без сети (сами проверки уязвимостей и секретов идут в CI, job ``supply-chain``, и ``make audit``):
- все внешние образы в compose-файлах, ``*.Dockerfile`` и CI закреплены как ``тег@sha256:<64>``,
  и один и тот же ``образ:тег`` везде закреплён одним дайджестом;
- в CI есть job ``supply-chain``: история Git целиком (fetch-depth 0), gitleaks, pip-audit,
  npm audit; блокирующие шаги не помечены ``continue-on-error``; версии инструментов в Makefile
  закреплены точно; pip-audit — по uv.lock с хешами, без установки пакетов;
- ``make test`` от сети не зависит (цели audit в него не входят);
- ``.gitleaksignore`` — только отпечатки «коммит:файл:правило:строка» (без шаблонов-масок)."""

# ruff: noqa: S603, S607
# git с фиксированными аргументами.

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
MAKEFILE = ROOT / "Makefile"
GITLEAKSIGNORE = ROOT / ".gitleaksignore"
COMPOSE_FILES = (
    ROOT / "infra" / "docker-compose.yml",
    ROOT / "infra" / "deploy" / "docker-compose.prod.yml",
    ROOT / "infra" / "tunnel" / "pc" / "docker-compose.tunnel.yml",
)
DOCKERFILES = tuple(sorted((ROOT / "infra").rglob("*Dockerfile")))
# Образы, которые собираются из этого репозитория (дайджеста у них нет — они не скачиваются).
LOCAL_IMAGES = re.compile(r"^feelings-[a-z-]+:")
PINNED = re.compile(r"^(?P<ref>[a-z0-9./_-]+:[A-Za-z0-9._-]+)@sha256:(?P<digest>[0-9a-f]{64})$")


class _ComposeLoader(yaml.SafeLoader):
    """Теги compose (``!override``, ``!reset``) — как обычные значения."""


def _compose_tag(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_ComposeLoader.add_multi_constructor("!", _compose_tag)


def _image_refs() -> list[tuple[str, str]]:
    """(файл, ссылка на образ) из compose-файлов, Dockerfile и CI."""
    refs: list[tuple[str, str]] = []
    for path in COMPOSE_FILES:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}  # noqa: S506
        for name, svc in (data.get("services") or {}).items():
            image = (svc or {}).get("image")
            if image and not LOCAL_IMAGES.match(image):
                refs.append((f"{path.name}:{name}", image))
    for path in DOCKERFILES:
        stages: set[str] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?\s*$", line, re.I)
            if not m:
                continue
            if m.group(1) not in stages:
                refs.append((path.name, m.group(1)))
            if m.group(2):
                stages.add(m.group(2))
    ci = CI.read_text(encoding="utf-8")
    for m in re.finditer(
        r"(?:docker create\s+|^\s+)((?:pgvector/pgvector|caddy)[^\s)]*)", ci, re.M
    ):
        refs.append(("ci.yml", m.group(1)))
    return refs


def test_dockerfiles_found() -> None:
    names = {p.name for p in DOCKERFILES}
    assert {"backend.Dockerfile", "caddy.Dockerfile", "tunnel.Dockerfile"} <= names


@pytest.mark.parametrize("where_ref", _image_refs(), ids=lambda x: f"{x[0]}={x[1].split('@')[0]}")
def test_every_external_image_pinned_by_digest(where_ref: tuple[str, str]) -> None:
    where, ref = where_ref
    assert PINNED.match(ref), f"{where}: {ref} — нужен тег@sha256:<дайджест> (docs/DEPLOY.md §6)"


def test_same_image_same_digest_everywhere() -> None:
    by_ref: dict[str, set[str]] = {}
    for _where, ref in _image_refs():
        m = PINNED.match(ref)
        if m:
            by_ref.setdefault(m.group("ref"), set()).add(m.group("digest"))
    assert by_ref, "не найдено ни одного закреплённого образа"
    for ref, digests in by_ref.items():
        assert len(digests) == 1, (ref, digests)
    # CI проверяет тем же PostgreSQL и тем же Caddy, что и стенд.
    ci = {r for w, r in _image_refs() if w == "ci.yml"}
    prod = {r for w, r in _image_refs() if w.startswith("docker-compose.prod.yml")}
    caddy_df = {r for w, r in _image_refs() if w == "caddy.Dockerfile"}
    assert len(ci) == 2
    assert ci <= prod | caddy_df


# =========================================================================== CI и Makefile


@pytest.fixture(scope="module")
def ci() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def test_ci_supply_chain_job(ci: dict) -> None:
    job = ci["jobs"]["supply-chain"]
    steps = job["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout.get("with", {}).get("fetch-depth") == 0  # gitleaks — вся история
    runs = {s.get("run", "").strip(): s for s in steps if s.get("run")}
    for target in ("make audit-secrets", "make audit-python", "make audit-npm"):
        assert target in runs, target
        step = runs[target]
        assert not step.get("continue-on-error"), target  # блокирующий шаг
    # Справочный шаг (dev-зависимости фронтенда) — единственный, кому разрешено падать.
    soft = [s for s in steps if s.get("continue-on-error")]
    assert len(soft) == 1 and "npm audit" in soft[0]["run"] and "--omit=dev" not in soft[0]["run"]
    # Права workflow — только чтение.
    assert ci["permissions"] == {"contents": "read"}


def _make_var(text: str, name: str) -> str:
    m = re.search(rf"^{name}\s*=\s*(\S+)\s*$", text, re.M)
    assert m, name
    return m.group(1)


def test_makefile_audit_targets_pinned() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    assert re.fullmatch(r"\d+\.\d+\.\d+", _make_var(text, "PIP_AUDIT_VERSION"))
    assert re.fullmatch(r"v\d+\.\d+\.\d+", _make_var(text, "GITLEAKS_VERSION"))
    rules = {}
    for m in re.finditer(r"^([a-z-]+):[^\n=]*\n((?:\t.*\n?)*)", text, re.M):
        rules[m.group(1)] = m.group(2)
    py = rules["audit-python"]
    assert "uv export --locked --no-dev" in py and "--format requirements-txt" in py
    assert "pip-audit==$(PIP_AUDIT_VERSION)" in py
    assert "--require-hashes" in py and "--disable-pip" in py
    assert "npm audit --omit=dev" in rules["audit-npm"]
    sec = rules["audit-secrets"]
    assert "github.com/zricethezav/gitleaks/v8@$(GITLEAKS_VERSION)" in sec
    assert "gitleaks git" in sec and "--redact" in sec and "--exit-code 1" in sec
    # Проверки с сетью не входят в обычный прогон тестов.
    test_line = re.search(r"^test:(.*)$", text, re.M)
    assert test_line and "audit" not in test_line.group(1)
    assert "audit" not in rules.get("backend-test", "") + rules.get("frontend-test", "")


def test_gitleaksignore_only_exact_fingerprints() -> None:
    lines = [
        ln.strip()
        for ln in GITLEAKSIGNORE.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert lines
    for ln in lines:
        assert re.fullmatch(r"[0-9a-f]{40}:[\w./-]+:[a-z0-9-]+:\d+", ln), ln
    # Отпечатки — на тестовые файлы (выдуманные значения), а не на код и настройки.
    for ln in lines:
        path = ln.split(":")[1]
        assert re.search(r"(^backend/tests/|\.test\.tsx?$)", path), ln
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    ).stdout.strip()  # fmt: skip
    if shallow != "false":
        pytest.skip("неполная история Git — коммиты отпечатков не проверить")
    for ln in lines:
        commit, path = ln.split(":")[:2]
        r = subprocess.run(["git", "cat-file", "-e", f"{commit}:{path}"], cwd=ROOT,
                           capture_output=True, check=False)  # fmt: skip
        assert r.returncode == 0, ln

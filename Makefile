.PHONY: install lint test db-up db-down dev-up dev-down db-roles backend-lint backend-test frontend-lint frontend-test \
	audit audit-python audit-npm audit-secrets

install:
	cd backend && uv sync --locked
	cd frontend && npm ci

lint: backend-lint frontend-lint
test: backend-test frontend-test

backend-lint:
	cd backend && uv run --locked ruff check . ../evals && uv run --locked ruff format --check . ../evals && uv run --locked mypy app ../evals/run.py ../evals/compare.py ../evals/adapters

backend-test:
	cd backend && uv run --locked pytest -q

frontend-lint:
	cd frontend && npm run lint

frontend-test:
	cd frontend && npm test

db-up:
	docker compose -f infra/docker-compose.yml up -d

db-down:
	docker compose -f infra/docker-compose.yml --profile workers down

# Локальное окружение целиком (нужен .env из .env.example): БД, Redis, миграции, роли входа
# (infra/db/roles.sql) и воркеры памяти и базы знаний. Только для разработки (docs/ADMIN.md).
COMPOSE_DEV = docker compose -f infra/docker-compose.yml --env-file .env --profile workers

dev-up:
	$(COMPOSE_DEV) up -d --build

dev-down:
	$(COMPOSE_DEV) down

# Миграции и роли входа в локальной БД без запуска воркеров (повторный запуск — смена паролей).
db-roles:
	$(COMPOSE_DEV) run --rm --build db-roles

# Проверка зависимостей и секретов (ревью 5.3, MINOR-9; CI — job supply-chain). Нужна сеть: базы
# уязвимостей PyPI/OSV, реестр npm, прокси модулей Go. В `make test` не входит.
# Версии инструментов закреплены; pip-audit проверяет ровно uv.lock (с хешами, без установки).
PIP_AUDIT_VERSION = 2.10.1
GITLEAKS_VERSION = v8.30.1
AUDIT_TMP ?= $(or $(RUNNER_TEMP),/tmp)

audit: audit-python audit-npm audit-secrets

audit-python:
	cd backend && uv export --locked --no-dev --no-emit-project --format requirements-txt \
		> $(AUDIT_TMP)/feelings-requirements.txt
	uvx --from pip-audit==$(PIP_AUDIT_VERSION) pip-audit --disable-pip --require-hashes \
		--progress-spinner off -r $(AUDIT_TMP)/feelings-requirements.txt

# Только зависимости, попадающие в сборку Mini App (dev-инструменты — справочно в CI).
audit-npm:
	cd frontend && npm audit --omit=dev

# Вся история Git; ложные срабатывания на выдуманных ключах тестов — .gitleaksignore (отпечатки).
# go install берёт модуль через proxy.golang.org и сверяет с базой контрольных сумм sum.golang.org.
audit-secrets:
	GOBIN=$(AUDIT_TMP)/feelings-bin go install github.com/zricethezav/gitleaks/v8@$(GITLEAKS_VERSION)
	$(AUDIT_TMP)/feelings-bin/gitleaks git --no-banner --redact --exit-code 1 .

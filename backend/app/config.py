"""Настройки приложения. Все секреты — только из переменных окружения (CLAUDE.md)."""

import logging
import os
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import Field, SecretStr
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ENV_PREFIX = "FEELINGS_"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix=ENV_PREFIX, extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Имена переменных по-прежнему без учёта регистра, но у «двойников» одного имени в разном
        регистре (A8-АР60-D1) побеждает точное имя в верхнем регистре — то, что видят точка входа
        стенда (env-guard), compose и скрипты оператора; без него разные значения — отказ старта."""
        if isinstance(env_settings, EnvSettingsSource):
            env_settings.env_vars = _settings_vars(env_settings, os.environ)
        if isinstance(dotenv_settings, DotEnvSettingsSource):
            raw = _read_dotenv(dotenv_settings)
            dotenv_settings.env_vars = _settings_vars(dotenv_settings, raw)
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    # По умолчанию — продуктив (ревью 2.1 э.2 MINOR-4): сервер без явного FEELINGS_ENV
    # выполняет все проверки продуктива (АР-33 — проверенные контакты помощи) и не даёт
    # запустить опрос бота; разработка и тесты задают dev/test/local явно (.env.example).
    env: str = "production"
    # Приложение — только под ролью входа feelings_api (АР-10); пароль задаётся окружением.
    database_url: str = "postgresql+asyncpg://feelings_api@localhost:5432/feelings"
    # Владелец схемы для Alembic; приложение под ним не работает.
    # Без значения по умолчанию (0.8): адрес владельца схемы с паролем — только из окружения.
    migration_database_url: str = ""
    redis_url: str = "redis://localhost:6379/0"
    telegram_bot_token: SecretStr = SecretStr("")
    # Максимальный возраст initData, секунд (ФТ-01)
    init_data_max_age_s: int = 3600  # АР-62: окно initData 1 ч (ревью 5.3 MINOR-1), было 24 ч (АР-9)
    session_secret: SecretStr = SecretStr("")
    # Ключи шифрования текстов при хранении (ТЗ §9.1 п.3, задача 4.2): набор
    # «id:base64url(32 байта)» через запятую и id текущего; проверка — app.core.crypto.
    encryption_keys: SecretStr = SecretStr("")
    encryption_key_id: str = ""
    # Ключ отпечатков записей памяти (задача 2.4, АР-36): base64url, не короче 32 байт; прежние
    # ключи — через запятую (только для проверки удалённых). Проверка — app.core.fingerprint.
    memory_fingerprint_key: SecretStr = SecretStr("")
    memory_fingerprint_keys_old: SecretStr = SecretStr("")
    # Воркер памяти (2.4): сессия завершена после паузы (Б-54, АР-36); аренда; сжатие (§6.3 п.3).
    memory_session_gap_min: int = Field(default=30, ge=1, le=7 * 24 * 60)
    memory_lease_min: int = Field(default=10, ge=1, le=24 * 60)
    memory_compact_every_h: int = Field(default=168, ge=1)
    memory_max_attempts: int = Field(default=5, ge=1)
    # Роль входа фонового воркера: член feelings_worker и feelings_app (NOINHERIT, Б-69).
    worker_database_url: str = ""
    # Воркер конвейера входящего (3.2, АР-44): аренда сообщения (повтор после недоступности
    # модели — по её истечении), предел попыток, опрос очереди (бюджет §10 — до 30 с).
    pipeline_lease_s: int = Field(default=180, ge=30, le=24 * 60 * 60)
    pipeline_max_attempts: int = Field(default=5, ge=1, le=100)
    pipeline_poll_s: float = Field(default=1.0, gt=0, le=60)
    pipeline_batch: int = Field(default=5, ge=1, le=100)
    # Набор промптов конвейера — обязателен, без значения по умолчанию (АР-26, АР-45): v0 —
    # прототип без прогона (только staging и разработка), в production — только прогнанный набор.
    pipeline_prompt_set: str = ""
    # Пауза воркера при ошибке настройки модели (лимит, ключ, модель не найдена), секунд (АР-45).
    pipeline_pause_s: int = Field(default=300, ge=5, le=24 * 60 * 60)
    # Воркер уведомлений (3.5, Б-47): аренда уведомления (повтор после сетевого сбоя — внутри
    # аренды, после падения — по её истечении), предел попыток, опрос очереди (§10 — до 30 с).
    notify_lease_s: int = Field(default=120, ge=60, le=24 * 60 * 60)
    notify_max_attempts: int = Field(default=5, ge=1, le=100)
    notify_poll_s: float = Field(default=1.0, gt=0, le=60)
    notify_batch: int = Field(default=10, ge=1, le=100)
    # Проверка токена бота при старте воркера уведомлений (getMe; 401/404 — код 78). Не задано —
    # на стенде и в продуктиве да, в разработке (dev/local/test) нет: тесты процесса и локальный
    # запуск без настоящего токена не ходят в Telegram.
    notify_check_token: bool | None = None
    session_ttl_s: int = 3600
    # Имя бота без «@» для ссылки-приглашения https://t.me/<бот>?startapp=<токен> (ФТ-03).
    # Не секрет; правила имени Telegram — 5–32 символа, латиница, цифры, «_».
    bot_username: str = Field(default="", pattern=r"^([A-Za-z][A-Za-z0-9_]{4,31})?$")
    # Секрет вебхука: Telegram присылает его в X-Telegram-Bot-Api-Secret-Token (задача 1.4).
    # Правила Telegram — 1–256 символов A-Z a-z 0-9 _ -; требуем не короче 32.
    telegram_webhook_secret: SecretStr = SecretStr("")
    # Адрес Mini App (https) для кнопки web_app в ответе на /start и кнопки меню (задача 1.4).
    webapp_url: str = ""
    # Личный чат (задача 2.1, этап 2). Дневной лимит реплик агенту на пользователя (ТЗ §10):
    # окно — календарные сутки UTC, счётчик — в Redis (`redis_url`); кризисные реплики
    # засчитываются, но не отклоняются (ТЗ §9.3).
    chat_daily_limit: int = Field(default=100, ge=1)
    # Черновики и отправка партнёру (ревью 5.3 MAJOR-1, ТЗ §10): свои дневные счётчики на
    # пользователя, окно и хранилище — как у чата (app.core.limits). ``draft_daily_limit`` —
    # `POST /drafts` и `/drafts/{id}/regenerate` (каждый — классификатор и модель-писатель);
    # ``send_daily_limit`` — `/drafts/{id}/send` и `/couple/messages/{id}/resend` (каждая —
    # 3–4 вызова модели в конвейере). Кризисный ответ лимит не блокирует (§9.3, принцип 7).
    draft_daily_limit: int = Field(default=50, ge=1)
    send_daily_limit: int = Field(default=30, ge=1)
    # Включение 429 на этих путях (контракт: `DraftRateLimited`, `SendRateLimited`, АР-61).
    # Выключать — только на время разбора сбоя: без лимита расходы на модель не ограничены.
    draft_limits_enabled: bool = True
    # Строка-комментарий SSE для поддержания соединения, если событий нет дольше (секунды).
    chat_keepalive_s: float = Field(default=15.0, gt=0)
    # Модели OpenRouter по ролям (гипотеза АР-19); ключ — OPENROUTER_API_KEY (не FEELINGS_).
    llm_writer_model: str = "anthropic/claude-sonnet-5.5"
    llm_classifier_model: str = "anthropic/claude-haiku-5.5"
    # Поставщик модели (задача 5.0-stub): ``openrouter`` — настоящий (по умолчанию); ``stub`` —
    # детерминированная заглушка без сети и без ключа (app.ai.stub_mode; ответы помечены «[тест]»)
    # для сквозных тестов, нагрузки и показа на ПК. ``stub`` допустим только при FEELINGS_ENV
    # из LLM_STUB_ENVS; в production и при опечатке — отказ старта (check_llm_config).
    llm_provider: str = "openrouter"
    # Явное подтверждение заглушки при staging (как флаг АР-60): на стенде/ПК заглушка подменяет и
    # классификатор безопасности — только для проверки интерфейса на себе, не для людей.
    # Без флага stub при staging — отказ старта; флаг вне dev/test/local/staging — отказ старта.
    llm_stub_ack: bool = False
    # Админ-API базы знаний (задача 2.6; АР-39). Только SHA-256 (hex) действующих токенов
    # администратора, через запятую — для ротации; пусто — админ-API закрыт (всегда 401).
    admin_token_sha256: str = ""
    # Подключение администратора: роль входа — член feelings_admin (Б-75), не feelings_api.
    admin_database_url: str = ""
    # Ограничение неудачных входов в админ-API (предложение A7, ADMIN.md §7; ревью 5.3 MINOR-2):
    # 401 считаются в Redis по адресу клиента (хеш) и всего; превышение — 429 до конца окна,
    # в том числе с верным токеном (контракт: `AdminRateLimited`, АР-61).
    admin_auth_limit_enabled: bool = True
    admin_auth_fail_per_ip: int = Field(default=10, ge=1)
    admin_auth_fail_ip_window_s: int = Field(default=900, ge=1)
    admin_auth_fail_total: int = Field(default=100, ge=1)
    admin_auth_fail_total_window_s: int = Field(default=3600, ge=1)
    # Предел тела запроса на уровне сервера (байты): тело больше не читается целиком в память.
    # Загрузка материала базы знаний — свой предел (20 МиБ файла + поля формы, app.api.admin_kb).
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    # ВРЕМЕННОЕ отступление от АР-33 (АР-60, решение оператора 2026-12-02): API стартует с
    # непроверенным оператором списком контактов помощи. Действует ТОЛЬКО при env=staging
    # (тестовый запуск на ПК, АР-59); при любом другом env включённый флаг — отказ старта
    # (app.help.check_help_contacts_config), чтобы он не дожил до продуктива незамеченным.
    # Снять до 4.7 и до тестирования с людьми вне круга оператора (Б-109).
    help_contacts_unverified_ack: bool = False


MIN_SESSION_SECRET_LEN = 32


class ConfigError(Exception):
    pass


def fold_case_twins(raw: Mapping[str, str | None]) -> dict[str, str | None]:
    """Переменные (окружение или ``.env``) → имена в нижнем регистре, как их ищет pydantic-settings
    без учёта регистра. Для имён с префиксом ``FEELINGS_`` в нескольких написаниях: точное имя в
    верхнем регистре побеждает; без него разные значения — ``ConfigError`` (в тексте только имена,
    значения могут быть секретами). Прочие имена — как в pydantic-settings (побеждает последнее)."""
    groups: dict[str, dict[str, str | None]] = {}
    for name, value in raw.items():
        groups.setdefault(name.lower(), {})[name] = value
    out: dict[str, str | None] = {}
    for low, variants in groups.items():
        canonical = low.upper()
        if canonical in variants:
            out[low] = variants[canonical]
            continue
        values = list(variants.values())
        if canonical.startswith(ENV_PREFIX) and len(set(values)) > 1:
            names = ", ".join(sorted(variants))
            raise ConfigError(
                f"conflicting variables differing only in case: {names}; use {canonical}"
            )
        out[low] = values[-1]
    return out


def _settings_vars(
    source: EnvSettingsSource, raw: Mapping[str, str | None]
) -> dict[str, str | None]:
    """Как ``parse_env_vars`` pydantic-settings (пустые значения, строка-None), но со свёрткой
    двойников ``fold_case_twins``."""
    out: dict[str, str | None] = {}
    for name, value in fold_case_twins(raw).items():
        if source.env_ignore_empty and value == "":
            continue
        out[name] = None if value is not None and value == source.env_parse_none_str else value
    return out


def _read_dotenv(source: DotEnvSettingsSource) -> dict[str, str | None]:
    """Файлы ``.env`` источника без свёртки регистра (python-dotenv, как в pydantic-settings);
    последующий файл перекрывает то же имя. Поиск в родительских каталогах не поддерживается."""
    if source.env_file_depth:
        raise ConfigError("env_file_depth is not supported by app.config.Settings")
    files = source.env_file
    if files is None:
        return {}
    if isinstance(files, (str, os.PathLike)):
        files = [files]
    raw: dict[str, str | None] = {}
    for item in files:
        path = Path(item).expanduser()
        if path.is_file() or path.is_fifo():
            raw.update(dotenv_values(path, encoding=source.env_file_encoding))
    return raw


def check_auth_config(settings: Settings) -> None:
    """Без токена бота и стойкого секрета сессии вход невозможен — отказ до любых записей в БД."""
    if not settings.telegram_bot_token.get_secret_value():
        raise ConfigError("FEELINGS_TELEGRAM_BOT_TOKEN is empty")
    if len(settings.session_secret.get_secret_value()) < MIN_SESSION_SECRET_LEN:
        raise ConfigError(
            f"FEELINGS_SESSION_SECRET must be at least {MIN_SESSION_SECRET_LEN} characters"
        )


def check_invite_config(settings: Settings) -> None:
    """Без имени бота ссылку-приглашение не собрать (ФТ-03)."""
    if not settings.bot_username:
        raise ConfigError("FEELINGS_BOT_USERNAME is empty")


_WEBHOOK_SECRET = re.compile(r"^[A-Za-z0-9_-]{32,256}$")


def _check_bot_token(settings: Settings) -> None:
    if not settings.telegram_bot_token.get_secret_value():
        raise ConfigError("FEELINGS_TELEGRAM_BOT_TOKEN is empty")


def _check_webapp_url(settings: Settings) -> None:
    url = urlsplit(settings.webapp_url)
    if url.scheme != "https" or not url.hostname:
        raise ConfigError("FEELINGS_WEBAPP_URL must be an https:// URL")


def check_bot_config(settings: Settings) -> None:
    """Без токена, стойкого секрета вебхука и адреса Mini App бот не работает (задача 1.4).
    Значения секретов в текст ошибки не попадают."""
    _check_bot_token(settings)
    if not _WEBHOOK_SECRET.fullmatch(settings.telegram_webhook_secret.get_secret_value()):
        raise ConfigError(
            "FEELINGS_TELEGRAM_WEBHOOK_SECRET must be 32-256 characters of A-Z a-z 0-9 _ -"
        )
    _check_webapp_url(settings)


def check_notify_config(settings: Settings) -> None:
    """Воркер уведомлений (3.5): токен бота и роль входа воркера обязательны; адрес Mini App —
    по желанию (без него уведомление уходит без кнопки), но если задан — только https."""
    _check_bot_token(settings)
    if not settings.worker_database_url:
        raise ConfigError("FEELINGS_WORKER_DATABASE_URL is empty (worker login role, Б-69)")
    if settings.webapp_url:
        _check_webapp_url(settings)


def check_bot_token_config(settings: Settings) -> None:
    """Для проверки токена (`python -m app.bot.check`) нужен только токен бота."""
    _check_bot_token(settings)


def check_dev_bot_config(settings: Settings) -> None:
    """Бот без сервера: опрос getUpdates (`python -m app.bot.poll`, только разработка) и
    настройка без вебхука (`python -m app.bot.setup --no-webhook`). Нужны токен и адрес
    Mini App (https) для кнопки web_app; секрет вебхука и БД не нужны. Проверку сервера
    (`check_bot_config`) не ослабляет."""
    _check_bot_token(settings)
    _check_webapp_url(settings)


_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def admin_token_hashes(settings: Settings) -> tuple[bytes, ...]:
    """SHA-256 действующих токенов администратора (байты). Неверная запись — ``ConfigError``
    (значение в текст ошибки не попадает)."""
    out: list[bytes] = []
    for raw in settings.admin_token_sha256.split(","):
        item = raw.strip().lower()
        if not item:
            continue
        if not _SHA256_HEX.fullmatch(item):
            raise ConfigError("FEELINGS_ADMIN_TOKEN_SHA256 must be comma-separated SHA-256 hex")
        out.append(bytes.fromhex(item))
    return tuple(out)


def check_admin_config(settings: Settings) -> None:
    """Токены администратора заданы — нужно и подключение администратора (Б-75)."""
    if admin_token_hashes(settings) and not settings.admin_database_url:
        raise ConfigError("FEELINGS_ADMIN_DATABASE_URL is empty while admin tokens are set")


logger = logging.getLogger(__name__)

LLM_OPENROUTER = "openrouter"
LLM_STUB = "stub"
LLM_PROVIDERS = (LLM_OPENROUTER, LLM_STUB)
# Окружения, где допустима модель-заглушка (точное совпадение; production и опечатки — нет).
LLM_STUB_ENVS = frozenset({"dev", "test", "local", "staging"})
# Окружение, где заглушке нужно явное подтверждение FEELINGS_LLM_STUB_ACK (стенд, ПК оператора).
LLM_STUB_ACK_ENV = "staging"


def check_llm_config(settings: Settings) -> None:
    """Задача 5.0-stub: переключатель поставщика модели. Неизвестное значение — отказ старта;
    ``stub`` — только в dev/test/local/staging: в production (и при любом другом ``env``) заглушка
    вместо модели — отказ старта, чтобы тестовые ответы не дошли до людей незамеченными. При
    staging (стенд, ПК оператора) — только с явным ``FEELINGS_LLM_STUB_ACK=true`` (как флаг АР-60):
    заглушка подменяет и классификатор безопасности (правила по словам). Флаг вне
    dev/test/local/staging — отказ старта (в production не действует никогда)."""
    if settings.llm_provider not in LLM_PROVIDERS:
        raise ConfigError("FEELINGS_LLM_PROVIDER must be openrouter or stub")
    if settings.llm_stub_ack and settings.env not in LLM_STUB_ENVS:
        raise ConfigError(
            "FEELINGS_LLM_STUB_ACK is not allowed with this FEELINGS_ENV (production never runs "
            "the stub model, task 5.0-stub); remove it from the environment"
        )
    if settings.llm_provider != LLM_STUB:
        if settings.llm_stub_ack:
            logger.warning(
                "FEELINGS_LLM_STUB_ACK is set, FEELINGS_LLM_PROVIDER is not stub: remove the flag"
            )
        return
    if settings.env not in LLM_STUB_ENVS:
        raise ConfigError(
            "FEELINGS_LLM_PROVIDER=stub is allowed only with FEELINGS_ENV dev, test, local or "
            "staging (test answers, task 5.0-stub); remove it from the environment"
        )
    if settings.env == LLM_STUB_ACK_ENV and not settings.llm_stub_ack:
        raise ConfigError(
            "FEELINGS_LLM_PROVIDER=stub with FEELINGS_ENV=staging requires "
            "FEELINGS_LLM_STUB_ACK=true: the stub replaces the model and the safety classifier "
            "(keyword rules) — interface check by the operator only, not for people (docs/LOCAL.md)"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()

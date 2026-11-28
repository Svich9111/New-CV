"""«Ответить с агентом» в чате, «Отправить снова», снятие аренды памяти (A1, бэклог 3.4).

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-28 20:00:00

ТЗ §2 п.2, §4.4 п.5, §6.1 п.6, §7, §10; DECISIONS.md АР-56 (дополнение), АР-51, АР-13, АР-38,
АР-45, АР-49 п.5; BACKLOG Б-8, Б-30, Б-86, Б-92; карточка 3.4 («Изменения контракта (A1)»).

1. **Реплика о входящем** (Б-8, ТЗ §4.4 п.5). Колонка ``conversation_messages.about_message_id
   uuid`` — у реплики владельца, отправленной по «Ответить с агентом»: id доставленного ему
   сообщения партнёра (``partner_messages``) текущей пары. Только id, без текста (текст агент
   получает из ``adapted_enc`` — то, что владелец видел, §6.1 п.6). Внешнего ключа нет
   (как ``memory_through_id``, АР-36): сообщение пары может исчезнуть вместе с парой, а
   ``ON DELETE SET NULL`` менял бы строки личного чата при удалении пары — лишние блокировки
   против порядка АР-13. Проверку «доставлено мне, текущая активная пара» делает слой доступа
   при сохранении реплики; сборка контекста читает сообщение ещё раз с теми же условиями.
   Только у ``author = 'owner'``: условие добавлено в CHECK ``ck_conversation_messages_owner_
   only_fields`` (имя прежнее — перечни ограничений 0018/0020 не меняются; downgrade
   возвращает условие 0020).
   RLS 0001 ``conv_messages_owner`` покрывает колонку; новых прав нет. Ключ идемпотентности
   АР-51: повтор с тем же ``client_message_id`` и другим id входящего — как «другой текст».
2. **«Отправить снова»** (Б-86, §2 п.2: явное действие автора). Колонка
   ``partner_messages.resent_at timestamptz`` — время последнего повторного «Отправить»;
   CHECK ``ck_partner_messages_resent_after_sent``: NULL или не раньше ``sent_at``. Прав у
   приложения на колонку нет (права ``partner_messages`` — по колонкам, 0001).
   ``app_resend_message(p_message uuid) RETURNS text`` (SECURITY DEFINER, ``search_path =
   public, pg_temp``, EXECUTE только ``feelings_app``): своё сообщение текущей активной пары,
   остановленное с причиной ``pipeline_error``/``attempts_exhausted`` → снова ``processing``
   (тот же одобренный оригинал ``original_enc``, тот же черновик ``sent``; причина снята,
   аренда и счётчик попыток обнулены, ``resent_at = now()``) — ``'queued'``. Уже не
   ``withheld`` (повтор нажатия, сообщение в конвейере или доставлено) — ``'unchanged'``,
   ничего не меняется (одна постановка на одно «Отправить снова»). Иные причины (``safety``,
   ``model_refusal``, ``couple_ended``) — SQLSTATE ``FA005``. Не своё, не текущей активной пары,
   нет такого — NULL (для API — 404, неразличимо). 42501 — нет ``app.user_id`` или пользователь
   удалён. Порядок блокировок (АР-13, АР-38, Б-45 — как завершения конвейера): строка автора
   ``FOR KEY SHARE`` → пара ``FOR KEY SHARE`` (ждёт выход и удаление аккаунта партнёра,
   совместима с конвейером и отправками) → сообщение ``FOR NO KEY UPDATE``; ключевые колонки не
   меняются, строка меняется один раз. Партнёр до доставки ничего не видит (лента получателю
   ``processing``/``withheld`` не показывает).
   ``pipeline_claim`` (та же сигнатура, права те же): предел ожидания 24 ч (АР-45) считается от
   ``COALESCE(resent_at, sent_at)`` — повторно поставленное старое сообщение не уходит сразу в
   ``attempts_exhausted``. Порядок очереди прежний (``sent_at, id``).
3. **Снятие аренды памяти** (Б-92, АР-49 п.5). ``memory_release(p_token uuid, p_count_attempt
   boolean) RETURNS boolean`` (SECURITY DEFINER, ``search_path = public, pg_temp``, EXECUTE
   только ``feelings_worker``) — по своему токену любой фазы (``extract``/``compact``): токен и
   вид аренды снимаются (агент сразу свободен для захвата), при ``p_count_attempt = false``
   попытка, прибавленная захватом, возвращается (счётчик −1, не ниже 0). ``false`` — токен
   чужой, устаревший, NULL или агента нет (аккаунт удалён); 22023 — ``p_count_attempt`` NULL.
   Одна строка агента (``UPDATE`` без смены ключевых колонок — как захваты 0010, без строки
   пользователя: функция ничего больше в транзакции не меняет, АР-38). Отметки извлечения и
   сжатия не трогает. Воркер памяти снимает так аренду задачи, на которой модель отклонила ключ,
   и захваченных, но не начатых задач пачки (пауза или остановка).

Выкладка: миграция строго до нового кода (новый код на схеме 0021 получает 42703/42883 в
новых путях; старый код на схеме 0022 работает — новые колонки NULL, новые функции не
вызываются).

Downgrade: функции 0022 удаляются, ``pipeline_claim`` — тело 0014, CHECK и колонки удаляются
(связь реплик с входящими и время повторной отправки теряются; повторно поставленные
сообщения остаются в своих статусах).
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rev(name: str) -> ModuleType:
    path = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_rev_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"не найдена ревизия: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R14 = _rev("0014_pipeline_release_crisis.py")
R20 = _rev("0020_billing_guard_chat_fixes.py")

OWNER_CK = R20.OWNER_CK
OWNER_ONLY = R20.OWNER_ONLY[:-1] + " AND about_message_id IS NULL)"
if not R20.OWNER_ONLY.endswith("NOT safety_recorded)"):
    raise RuntimeError("условие owner_only_fields 0020 не совпадает с ожидаемым")

SCHEMA = (
    "ALTER TABLE conversation_messages ADD COLUMN about_message_id uuid",
    f"ALTER TABLE conversation_messages DROP CONSTRAINT {OWNER_CK}",
    f"ALTER TABLE conversation_messages ADD CONSTRAINT {OWNER_CK} CHECK ({OWNER_ONLY})",
    "ALTER TABLE partner_messages ADD COLUMN resent_at timestamptz",
    "ALTER TABLE partner_messages ADD CONSTRAINT ck_partner_messages_resent_after_sent "
    "CHECK (resent_at IS NULL OR resent_at >= sent_at)",
)

DROP_SCHEMA = (
    "ALTER TABLE partner_messages DROP CONSTRAINT IF EXISTS ck_partner_messages_resent_after_sent",
    "ALTER TABLE partner_messages DROP COLUMN IF EXISTS resent_at",
    f"ALTER TABLE conversation_messages DROP CONSTRAINT {OWNER_CK}",
    f"ALTER TABLE conversation_messages ADD CONSTRAINT {OWNER_CK} CHECK ({R20.OWNER_ONLY})",
    "ALTER TABLE conversation_messages DROP COLUMN IF EXISTS about_message_id",
)

_STALE_0014 = "m.sent_at < now() - interval '24 hours' AS stale"
CLAIM = R14.CLAIM.replace(
    _STALE_0014, "COALESCE(m.resent_at, m.sent_at) < now() - interval '24 hours' AS stale", 1
)
if CLAIM == R14.CLAIM or "CREATE OR REPLACE FUNCTION pipeline_claim" not in CLAIM:
    raise RuntimeError("тело pipeline_claim 0014 не совпадает с ожидаемым")

RESEND = r"""
CREATE FUNCTION app_resend_message(p_message uuid) RETURNS text
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
    AS $f$
    DECLARE
        v_uid uuid := public.app_uid();
        v_couple uuid;
        v_status public.partner_message_status;
        v_reason varchar;
        v_recipient uuid;
    BEGIN
        IF v_uid IS NULL THEN RAISE EXCEPTION 'no user' USING ERRCODE = '42501'; END IF;
        -- Порядок блокировок (АР-13, АР-38, Б-45): автор → пара → сообщение. FOR KEY SHARE
        -- автора ждёт удаление его аккаунта (FOR UPDATE) и совместим с остальным.
        PERFORM 1 FROM public.users WHERE id = v_uid AND deleted_at IS NULL FOR KEY SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'no user' USING ERRCODE = '42501'; END IF;
        SELECT cm.couple_id INTO v_couple FROM public.couple_members cm
          JOIN public.couples c ON c.id = cm.couple_id
         WHERE cm.user_id = v_uid AND cm.active AND c.status = 'active';
        IF v_couple IS NULL THEN RETURN NULL; END IF;
        -- Пара: ждёт выход и удаление аккаунта партнёра (FOR UPDATE пары), после ожидания —
        -- перепроверка: пара могла распасться.
        PERFORM 1 FROM public.couples c
         WHERE c.id = v_couple AND c.status = 'active'
           AND EXISTS (SELECT 1 FROM public.couple_members cm
                        WHERE cm.couple_id = c.id AND cm.user_id = v_uid AND cm.active)
           FOR KEY SHARE OF c;
        IF NOT FOUND THEN RETURN NULL; END IF;
        SELECT m.status, m.withheld_reason, m.recipient_id INTO v_status, v_reason, v_recipient
          FROM public.partner_messages m
         WHERE m.id = p_message AND m.couple_id = v_couple AND m.author_id = v_uid
           FOR NO KEY UPDATE OF m;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF v_status <> 'withheld' THEN
            RETURN 'unchanged';  -- уже в конвейере или доставлено: повтор — без постановки
        END IF;
        IF v_reason IS NULL OR v_reason NOT IN ('pipeline_error', 'attempts_exhausted')
           OR v_recipient IS NULL THEN
            RAISE EXCEPTION 'not resendable' USING ERRCODE = 'FA005';
        END IF;
        -- Тот же одобренный оригинал: original_enc и черновик (sent) не меняются; партнёр до
        -- доставки ничего не видит. Строка сообщения меняется один раз.
        UPDATE public.partner_messages m
           SET status = 'processing', withheld_reason = NULL, work_lease_token = NULL,
               work_lease_until = NULL, work_attempts = 0, resent_at = now()
         WHERE m.id = p_message;
        RETURN 'queued';
    END $f$
"""

MEMORY_RELEASE = r"""
CREATE FUNCTION memory_release(p_token uuid, p_count_attempt boolean) RETURNS boolean
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
    AS $f$
    BEGIN
        IF p_count_attempt IS NULL THEN
            RAISE EXCEPTION 'bad release' USING ERRCODE = '22023';
        END IF;
        IF p_token IS NULL THEN RETURN false; END IF;
        -- Одна строка агента, ключевые колонки не меняются (как захваты 0010; АР-38).
        UPDATE public.agents a
           SET memory_lease_token = NULL, memory_lease_kind = NULL,
               memory_attempts = CASE WHEN p_count_attempt THEN a.memory_attempts
                                      ELSE GREATEST(a.memory_attempts - 1, 0) END
         WHERE a.memory_lease_token = p_token;
        RETURN FOUND;
    END $f$
"""

RESEND_SIGNATURE = "app_resend_message(uuid)"
MEMORY_RELEASE_SIGNATURE = "memory_release(uuid, boolean)"


def upgrade() -> None:
    for stmt in SCHEMA:
        op.execute(stmt)
    op.execute(CLAIM)
    op.execute(RESEND)
    op.execute(f"REVOKE ALL ON FUNCTION {RESEND_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RESEND_SIGNATURE} TO feelings_app")
    op.execute(MEMORY_RELEASE)
    op.execute(f"REVOKE ALL ON FUNCTION {MEMORY_RELEASE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {MEMORY_RELEASE_SIGNATURE} TO feelings_worker")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {MEMORY_RELEASE_SIGNATURE}")
    op.execute(f"DROP FUNCTION IF EXISTS {RESEND_SIGNATURE}")
    op.execute(R14.CLAIM)
    for stmt in DROP_SCHEMA:
        op.execute(stmt)

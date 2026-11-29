"""«Ответить с агентом» в чате, «Отправить снова», снятие аренды памяти (A1, бэклог 3.4).

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-28 20:00:00

ТЗ §2 п.2, §4.4 п.5, §4.5 п.2, §6.1 п.6, §7, §9.2, §10; DECISIONS.md АР-56 (дополнение), АР-58,
АР-51, АР-13, АР-38, АР-45, АР-49 п.5; BACKLOG Б-8, Б-30, Б-86, Б-92; карточка 3.4 («Изменения
контракта (A1)»); раунд 1 — A8-0022-1, ревью MINOR-3/4/5/7 (п.4, п.5, блокировки, downgrade).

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

4. **Черновик принадлежит паре, в которой создан** (ревью A8-0022-1, ТЗ §4.5 п.2, §6.1, §9.2).
   Колонка ``message_drafts.couple_id uuid`` (вне §7, АР-58 п.6) — пара владельца на момент
   создания. Ставит **только БД**: триггер ``message_drafts_couple`` (BEFORE INSERT OR UPDATE OF
   couple_id, без SECURITY DEFINER — читает лишь свою пару под RLS) при вставке берёт текущую
   активную пару владельца агента (значение из запроса игнорируется; нет пары — NULL), при
   изменении возвращает прежнее (колонка неизменна). Без внешнего ключа (как
   ``about_message_id``, ``memory_through_id``): каскад от удаления пары менял бы черновики
   другого участника против порядка АР-13. Заполнение существующих строк: отправленные — по
   ``partner_messages.draft_id``; прочие — текущая активная пара владельца, если черновик создан
   не раньше его вступления в неё (``joined_at``); не отнесённые к паре незавершённые
   (``draft``/``approved``) закрываются (``rejected``) — их пара могла распасться. Слой доступа
   отдаёт, правит, перегенерирует, отклоняет и отправляет только черновики текущей активной
   пары (прочие — 404, неразличимо). Черновик без пары (``couple_id`` NULL: владелец при
   создании не состоял в активной паре, или черновик с 0021 не отнесён к паре) — тоже «не эта
   пара» (раунд 2, ревью MINOR-A; A8 р.2, наблюдение 1 — одно правило для остановленных и
   отклонённых черновиков прежних пар до и после 0022). API черновик без пары не создаёт, а
   черновик, собранный в одной паре, к другой не привязывает (A8-0022-3: пара запоминается до
   сборки контекста и сверяется с ``RETURNING couple_id``). ``app_send_draft`` (тело 0005,
   сигнатура и права те же) под своими блокировками дополнительно отказывает черновику другой
   пары и без пары — FA003 (409 ``couple_not_active``). ``app_leave_couple`` (тело 0003, сигнатура и права те же):
   незавершённые черновики распавшейся пары обоих участников — ``rejected`` (статус модели §7,
   без записи в журналы); строки, занятые в этот момент другой транзакцией, пропускаются
   (``SKIP LOCKED``: выход не ждёт черновик — нет встречного порядка «черновик → пара» у
   ``app_send_draft``); пропущенный черновик всё равно не отдаётся и не отправляется (другая
   пара). Частичный индекс ``ix_message_drafts_couple_open`` — для закрытия при выходе.
5. **Предел «Отправить снова»** (ревью MINOR-3, ТЗ §10; АР-58 п.7). Колонка
   ``partner_messages.resend_count smallint NOT NULL DEFAULT 0`` (без перезаписи таблицы,
   PostgreSQL ≥ 11), CHECK ``ck_partner_messages_resend_count``: не меньше 0, больше 0 — только
   при ``resent_at``. ``app_resend_message`` ставит сообщение не более ``RESEND_LIMIT``
   (3) раз: четвёртое нажатие — SQLSTATE ``FA006`` (для API — 409 ``not_resendable``), ничего
   не меняется. Повтор нажатия уже поставленного (``'unchanged'``) счётчик не тратит.

6. **Закрытый черновик не открывается снова** (A8 р.2, наблюдение 2). Политика RLS
   ``drafts_update`` (0001): к ``sent``/``blocked`` добавлен ``rejected`` — ``feelings_app``
   не меняет отклонённый черновик (не вернёт его в ``draft``). Приложение и раньше этого не
   делало («Не отправлять» уже отклонённого — без изменений); функции SECURITY DEFINER
   (``app_leave_couple``, удаление аккаунта) RLS не подчиняются. Downgrade — политика 0001.

CHECK-ограничения добавляются ``NOT VALID`` и проверяются ``VALIDATE CONSTRAINT`` следующей
командой (как 0021, ревью MINOR-7). Выигрыша по блокировке в одной транзакции Alembic нет:
``ACCESS EXCLUSIVE`` от ``ADD COLUMN`` на ``conversation_messages``, ``partner_messages`` и
``message_drafts`` держится до конца миграции, а ``VALIDATE`` и заполнение ``couple_id``
проходят таблицы целиком (``DEPLOY.md``, окно выкладки).

Выкладка: миграция строго до нового кода (новый код на схеме 0021 получает 42703/42883 в
новых путях; старый код на схеме 0022 работает — новые колонки NULL/0, новые функции не
вызываются; старый код уже не отправляет черновики прежней пары и без пары — проверку делает
``app_send_draft``; окно «схема 0022, старый код» — ``DEPLOY.md``).

Downgrade: функции 0022 и триггер удаляются, ``pipeline_claim`` — тело 0014,
``app_send_draft`` — тело 0005, ``app_leave_couple`` — тело 0003, политика ``drafts_update`` —
0001, индекс, CHECK и колонки удаляются (каталог — ровно чистой 0021). Теряются связь реплик с входящими, время и число
повторных отправок, пара черновика. Статусы строк не возвращаются: черновики, закрытые при
выходе или при upgrade, остаются ``rejected``; повторно поставленное сообщение остаётся в
своём статусе, но предел ожидания 24 ч снова считается от ``sent_at`` (тело 0014): старое
сообщение (``sent_at`` больше 24 ч назад) в ``processing`` при следующем захвате уйдёт в
``attempts_exhausted`` (ревью MINOR-4). Аренды памяти и их счётчики не меняются.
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


R03 = _rev("0003_couple_functions_fixes.py")
R05 = _rev("0005_account_delete.py")
R14 = _rev("0014_pipeline_release_crisis.py")
R20 = _rev("0020_billing_guard_chat_fixes.py")

RESEND_LIMIT = 3  # «Отправить снова» на одно сообщение (АР-58 п.7)

OWNER_CK = R20.OWNER_CK
OWNER_ONLY = R20.OWNER_ONLY[:-1] + " AND about_message_id IS NULL)"
if not R20.OWNER_ONLY.endswith("NOT safety_recorded)"):
    raise RuntimeError("условие owner_only_fields 0020 не совпадает с ожидаемым")

RESENT_CK = "ck_partner_messages_resent_after_sent"
RESEND_COUNT_CK = "ck_partner_messages_resend_count"

# Заполнение пары черновика (п.4): отправленные — по сообщению; прочие — текущая активная пара
# владельца, если черновик создан после его вступления в неё; не отнесённые незавершённые —
# закрываются. Триггер создаётся после заполнения (иначе UPDATE OF couple_id вернул бы NULL).
DRAFTS_BACKFILL = (
    "UPDATE message_drafts md SET couple_id = pm.couple_id "
    "FROM partner_messages pm WHERE pm.draft_id = md.id",
    "UPDATE message_drafts md SET couple_id = cm.couple_id "
    "FROM agents a JOIN couple_members cm ON cm.user_id = a.user_id AND cm.active "
    "JOIN couples c ON c.id = cm.couple_id AND c.status = 'active' "
    "WHERE a.id = md.agent_id AND md.couple_id IS NULL AND md.created_at >= cm.joined_at",
    "UPDATE message_drafts SET status = 'rejected', updated_at = now() "
    "WHERE couple_id IS NULL AND status IN ('draft', 'approved')",
)

SCHEMA = (
    "ALTER TABLE conversation_messages ADD COLUMN about_message_id uuid",
    f"ALTER TABLE conversation_messages DROP CONSTRAINT {OWNER_CK}",
    # NOT VALID + VALIDATE (ревью MINOR-7, как 0021): проверка строк — отдельной командой.
    f"ALTER TABLE conversation_messages ADD CONSTRAINT {OWNER_CK} CHECK ({OWNER_ONLY}) NOT VALID",
    f"ALTER TABLE conversation_messages VALIDATE CONSTRAINT {OWNER_CK}",
    "ALTER TABLE partner_messages ADD COLUMN resent_at timestamptz",
    "ALTER TABLE partner_messages ADD COLUMN resend_count smallint NOT NULL DEFAULT 0",
    f"ALTER TABLE partner_messages ADD CONSTRAINT {RESENT_CK} "
    "CHECK (resent_at IS NULL OR resent_at >= sent_at) NOT VALID",
    f"ALTER TABLE partner_messages VALIDATE CONSTRAINT {RESENT_CK}",
    f"ALTER TABLE partner_messages ADD CONSTRAINT {RESEND_COUNT_CK} "
    "CHECK (resend_count >= 0 AND (resend_count = 0 OR resent_at IS NOT NULL)) NOT VALID",
    f"ALTER TABLE partner_messages VALIDATE CONSTRAINT {RESEND_COUNT_CK}",
    "ALTER TABLE message_drafts ADD COLUMN couple_id uuid",
    *DRAFTS_BACKFILL,
    "CREATE INDEX ix_message_drafts_couple_open ON message_drafts (couple_id) "
    "WHERE status IN ('draft', 'approved')",
)

DROP_SCHEMA = (
    "DROP INDEX IF EXISTS ix_message_drafts_couple_open",
    "ALTER TABLE message_drafts DROP COLUMN IF EXISTS couple_id",
    f"ALTER TABLE partner_messages DROP CONSTRAINT IF EXISTS {RESEND_COUNT_CK}",
    f"ALTER TABLE partner_messages DROP CONSTRAINT IF EXISTS {RESENT_CK}",
    "ALTER TABLE partner_messages DROP COLUMN IF EXISTS resend_count",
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


def _patch(body: str, anchor: str, addition: str, what: str) -> str:
    """Вставить ``addition`` после единственного вхождения ``anchor`` в тело прежней ревизии."""
    if body.count(anchor) != 1:
        raise RuntimeError(f"тело {what} прежней ревизии не совпадает с ожидаемым")
    return body.replace(anchor, anchor + addition, 1)


# app_send_draft (тело 0005): черновик не текущей активной пары — FA003 (409
# couple_not_active) сразу после блокировки черновика, раньше проверки статуса (закрытый при
# выходе черновик — тоже «пара не активна», а не «нельзя изменить»), и ещё раз после
# перепроверки пары под блокировками.
_SEND_LOCK_ANCHOR = """            WHERE md.id = p_draft AND a.user_id = v_uid FOR UPDATE OF md;
"""
_SEND_ANCHOR = """        IF v_couple IS NULL OR v_recipient IS NULL
           OR v_recipient IS DISTINCT FROM v_locked THEN
            RAISE EXCEPTION 'no active couple' USING ERRCODE = 'FA003';
        END IF;
"""
SEND_DRAFT = _patch(
    _patch(
        R05.SEND_DRAFT,
        _SEND_LOCK_ANCHOR,
        """        -- 0022 (A8-0022-1, ТЗ §4.5 п.2): черновик прежней (или распавшейся) пары не уходит.
        -- Черновик без пары (NULL) — тоже не этой пары: отправка без пары невозможна.
        IF FOUND AND (d.couple_id IS NULL OR d.couple_id IS DISTINCT FROM (
               SELECT cm.couple_id FROM public.couple_members cm
                 JOIN public.couples c ON c.id = cm.couple_id
                WHERE cm.user_id = v_uid AND cm.active AND c.status = 'active')) THEN
            RAISE EXCEPTION 'no active couple' USING ERRCODE = 'FA003';
        END IF;
""",
        "app_send_draft",
    ),
    _SEND_ANCHOR,
    """        IF d.couple_id IS DISTINCT FROM v_couple THEN  -- 0022: после ожиданий (NULL — тоже)
            RAISE EXCEPTION 'no active couple' USING ERRCODE = 'FA003';
        END IF;
""",
    "app_send_draft",
)

# app_leave_couple (тело 0003): незавершённые черновики распавшейся пары закрываются.
LEAVE_0003 = R03._expand(R03.LEAVE_COUPLE)
_LEAVE_ANCHOR = """        UPDATE public.invites SET status = 'revoked'
            WHERE couple_id = v_couple AND status = 'active';
"""
LEAVE_COUPLE = _patch(
    LEAVE_0003,
    _LEAVE_ANCHOR,
    """        -- 0022 (A8-0022-1, ТЗ §4.5 п.2): незавершённые черновики обоих участников —
        -- rejected. SKIP LOCKED: выход не ждёт черновик (у app_send_draft порядок «черновик →
        -- пара»); пропущенный черновик не отдаётся и не отправляется — пара уже другая.
        UPDATE public.message_drafts md SET status = 'rejected', updated_at = now()
         WHERE md.id IN (SELECT d.id FROM public.message_drafts d
                          WHERE d.couple_id = v_couple AND d.status IN ('draft', 'approved')
                            FOR UPDATE SKIP LOCKED);
""",
    "app_leave_couple",
)

DRAFT_COUPLE = r"""
CREATE FUNCTION message_drafts_couple() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
    AS $f$
    BEGIN
        -- 0022 (A8-0022-1): пара черновика ставит только БД — текущая активная пара владельца
        -- агента при вставке (нет — NULL), затем не меняется.
        IF TG_OP = 'INSERT' THEN
            NEW.couple_id := (
                SELECT cm.couple_id FROM public.agents a
                  JOIN public.couple_members cm ON cm.user_id = a.user_id AND cm.active
                  JOIN public.couples c ON c.id = cm.couple_id AND c.status = 'active'
                 WHERE a.id = NEW.agent_id);
        ELSE
            NEW.couple_id := OLD.couple_id;
        END IF;
        RETURN NEW;
    END $f$
"""
DRAFT_COUPLE_TRIGGER = (
    "CREATE TRIGGER message_drafts_couple BEFORE INSERT OR UPDATE OF couple_id "
    "ON message_drafts FOR EACH ROW EXECUTE FUNCTION message_drafts_couple()"
)

# Политика drafts_update (A8 р.2, наблюдение 2): приложение не возвращает отклонённый черновик
# обратно — закрытые (rejected, в том числе при выходе из пары и при upgrade), отправленные и
# остановленные строки feelings_app не меняет. Тело 0001 — для downgrade.
DRAFTS_UPDATE_0001 = (
    "CREATE POLICY drafts_update ON message_drafts FOR UPDATE TO feelings_app "
    "USING (EXISTS (SELECT 1 FROM agents a WHERE a.id = agent_id) "
    "AND status NOT IN ('sent', 'blocked')) "
    "WITH CHECK (EXISTS (SELECT 1 FROM agents a WHERE a.id = agent_id) AND status <> 'sent')"
)
DRAFTS_UPDATE = DRAFTS_UPDATE_0001.replace(
    "status NOT IN ('sent', 'blocked')", "status NOT IN ('sent', 'blocked', 'rejected')", 1
)
if DRAFTS_UPDATE == DRAFTS_UPDATE_0001:
    raise RuntimeError("политика drafts_update 0001 не совпадает с ожидаемой")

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
        v_count smallint;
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
        SELECT m.status, m.withheld_reason, m.recipient_id, m.resend_count
          INTO v_status, v_reason, v_recipient, v_count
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
        -- Предел повторов (АР-58 п.7, ТЗ §10): каждый круг — до пяти попыток с вызовами моделей.
        IF v_count >= @RESEND_LIMIT@ THEN
            RAISE EXCEPTION 'resend limit' USING ERRCODE = 'FA006';
        END IF;
        -- Тот же одобренный оригинал: original_enc и черновик (sent) не меняются; партнёр до
        -- доставки ничего не видит. Строка сообщения меняется один раз.
        UPDATE public.partner_messages m
           SET status = 'processing', withheld_reason = NULL, work_lease_token = NULL,
               work_lease_until = NULL, work_attempts = 0, resent_at = now(),
               resend_count = m.resend_count + 1
         WHERE m.id = p_message;
        RETURN 'queued';
    END $f$
""".replace("@RESEND_LIMIT@", str(RESEND_LIMIT))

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
DRAFT_COUPLE_SIGNATURE = "message_drafts_couple()"


def upgrade() -> None:
    for stmt in SCHEMA:
        op.execute(stmt)
    op.execute(DRAFT_COUPLE)
    op.execute(f"REVOKE ALL ON FUNCTION {DRAFT_COUPLE_SIGNATURE} FROM PUBLIC")
    op.execute(DRAFT_COUPLE_TRIGGER)
    op.execute(SEND_DRAFT)
    op.execute(LEAVE_COUPLE)
    op.execute("DROP POLICY drafts_update ON message_drafts")
    op.execute(DRAFTS_UPDATE)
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
    op.execute("DROP POLICY IF EXISTS drafts_update ON message_drafts")
    op.execute(DRAFTS_UPDATE_0001)
    op.execute(LEAVE_0003)
    op.execute(R05.SEND_DRAFT)
    op.execute("DROP TRIGGER IF EXISTS message_drafts_couple ON message_drafts")
    op.execute(f"DROP FUNCTION IF EXISTS {DRAFT_COUPLE_SIGNATURE}")
    for stmt in DROP_SCHEMA:
        op.execute(stmt)

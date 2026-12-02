import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { helpNote } from "../api/help";
import { errorText, isDailyLimit } from "../api/messages";
import type { ExportText, HelpContact, PartnerMessage } from "../api/types";
import { useApp } from "../app/store";
import { CRISIS_BLOCKS, withheldCrisisBlocks } from "../couple/crisis";
import type { CoupleSession } from "../couple/session";
import { useTelegram } from "../telegram/context";
import { formatMoment } from "../ui/format";
import { Heading } from "../ui/Heading";
import { Loading, Notice } from "../ui/Notice";
import { HelpLine } from "./Draft";
import { HelpContacts } from "./Help";

/** Контакты помощи для протокола у остановленного сообщения и пометка «список не проверен» (Б-110). */
interface HelpShown {
  contacts: HelpContact[];
  note: string | null;
}

/** Размер страницы ленты. */
export const FEED_PAGE = 30;

/** Статус отправленного — словами (ТЗ §8: состояние подписью, не только цветом). */
export const OUTGOING_STATUS: Record<PartnerMessage["status"], string> = {
  processing: "Обрабатывается",
  delivered: "Доставлено",
  read: "Прочитано",
  answered: "Отвечено",
  withheld: "Не доставлено",
};

/** Статус полученного. */
export const INCOMING_STATUS: Partial<Record<PartnerMessage["status"], string>> = {
  delivered: "Новое",
  read: "Прочитано",
  answered: "Отвечено",
};

export const UNAVAILABLE = "Текст недоступен: его не удалось расшифровать.";

const plain = (t: ExportText): string | null => (typeof t === "string" ? t : null);
const errText = (e: unknown, op: "coupleMessages" | "messageOriginal" | "messageResend") =>
  e instanceof ApiError ? e.message : errorText("internal", undefined, undefined, op);

/** Почему не доставлено — подпись для автора по причине (АР-44, Б-86). */
function withheldText(reason: PartnerMessage["withheld_reason"]): string {
  switch (reason) {
    case "safety":
      return "Не отправлено: сообщение остановлено проверкой безопасности. Партнёр его не получил и о нём не узнает.";
    case "model_refusal":
      return "Не доставлено: сервис не смог обработать это сообщение. Партнёр его не получил. Твой текст сохранён здесь.";
    case "pipeline_error":
      return "Не доставлено: сбой при обработке. Партнёр его не получил. Твой текст сохранён здесь — его можно отправить снова.";
    case "attempts_exhausted":
      return "Не доставлено: сервис не успел обработать сообщение. Партнёр его не получил. Твой текст сохранён здесь — его можно отправить снова.";
    case "couple_ended":
      return "Не доставлено: пара больше не активна.";
    default:
      return "Не доставлено. Партнёр это сообщение не получил.";
  }
}

/** Карточка показана на экране: колбэк один раз за показ (IntersectionObserver; без него — сразу). */
function useShown(enabled: boolean, onShown: () => void) {
  const ref = useRef<HTMLElement | null>(null);
  const cb = useRef(onShown);
  useLayoutEffect(() => {
    cb.current = onShown;
  });
  useEffect(() => {
    const el = ref.current;
    if (!enabled || !el) return;
    if (typeof IntersectionObserver !== "function") {
      cb.current();
      return;
    }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) cb.current();
    });
    io.observe(el);
    return () => io.disconnect();
  }, [enabled]);
  return ref;
}

/**
 * Отметка «прочитано» (`POST /couple/messages/{id}/read`): одна на сообщение за сессию; ошибка — молча, повтор при
 * следующем показе (сервер повтор принимает без изменений).
 */
function markRead(couple: CoupleSession, api: ReturnType<typeof useApp>["api"], id: string, onDone: () => void) {
  if (couple.readDone.has(id) || couple.readPending.has(id)) return;
  couple.readPending.add(id);
  api.messageRead(id).then(
    () => {
      couple.readPending.delete(id);
      couple.readDone.add(id);
      onDone();
    },
    () => {
      couple.readPending.delete(id);
    },
  );
}

/** «Отправить снова» под своим сообщением: идёт запрос или его итог (ошибка — подписью, `role="alert"`). */
type ResendState = { busy: boolean; error?: string; notResendable?: boolean; limited?: boolean };

/** Причины, при которых сервер повторяет тот же одобренный текст (Б-86, АР-58 п.2). */
const RESENDABLE: ReadonlySet<string> = new Set(["pipeline_error", "attempts_exhausted"]);

function Outgoing({
  m,
  contacts,
  resend,
  onHelp,
  onChat,
  onResend,
}: {
  m: PartnerMessage;
  contacts: HelpShown | null;
  resend: ResendState | undefined;
  onHelp: () => void;
  onChat: () => void;
  onResend: () => void;
}) {
  const text = plain(m.text);
  const reason = m.status === "withheld" ? (m.withheld_reason ?? null) : null;
  // Набор блоков сервера по всем признакам (АР-57), иначе — консервативный по главному типу (`src/couple/crisis.ts`).
  const protocol = withheldCrisisBlocks(m);
  return (
    <li className="feed__item feed__item--out" data-direction="outgoing" data-id={m.id} data-status={m.status}>
      <div className="sent">
        <span className="visually-hidden">Ты: </span>
        <span className={text === null ? "sent__text muted" : "sent__text"}>{text ?? UNAVAILABLE}</span>
        <span className="sent__status">
          Ты · {formatMoment(m.sent_at)} · <b>{OUTGOING_STATUS[m.status]}</b>
        </span>
      </div>
      {m.status === "processing" && (
        <p className="feed__note small muted">Сообщение проверяется и готовится к доставке.</p>
      )}
      {m.status === "withheld" && (
        <div className="feed__withheld small" data-withheld={reason ?? "unknown"}>
          <p>{withheldText(reason)}</p>
          {reason === "safety" && (
            <section
              className="crisis"
              aria-label="Контакты помощи"
              data-crisis={m.withheld_crisis ?? "general"}
              data-protocol={protocol.source}
            >
              {protocol.blocks.map((b) => (
                <p key={b} className="crisis__text">
                  {CRISIS_BLOCKS[b]}
                </p>
              ))}
              <h3 className="crisis__title">Помощь рядом</h3>
              <HelpContacts contacts={contacts?.contacts ?? []} note={contacts?.note ?? null} />
              <button type="button" className="btn btn--block btn--ghost" onClick={onHelp}>
                Все контакты помощи
              </button>
            </section>
          )}
          {reason === "model_refusal" && (
            // Повтор того же текста не поможет (контракт `withheld_reason`, Б-86): помощь и путь через чат.
            <>
              <HelpLine onHelp={onHelp} />
              <button type="button" className="btn btn--ghost" onClick={onChat}>
                Подготовить заново
              </button>
            </>
          )}
          {reason !== null && RESENDABLE.has(reason) && (
            <>
              {resend?.error && <Notice kind="error">{resend.error}</Notice>}
              {/* Дневной лимит отправок (АР-61): отказ до проверки безопасности конвейера — строка о помощи (§2 п.7). */}
              {resend?.limited && <HelpLine onHelp={onHelp} />}
              {resend?.limited ? null : resend?.notResendable ? (
                <button type="button" className="btn btn--ghost" onClick={onChat}>
                  Подготовить заново
                </button>
              ) : (
                // Тот же одобренный текст снова в конвейер — только по нажатию автора (ТЗ §2 п.2).
                <button
                  type="button"
                  className="btn btn--ghost"
                  disabled={resend?.busy}
                  aria-busy={resend?.busy || undefined}
                  onClick={onResend}
                >
                  {resend?.busy ? "Отправляем снова…" : "Отправить снова"}
                </button>
              )}
            </>
          )}
        </div>
      )}
    </li>
  );
}

function Incoming({
  m,
  partner,
  original,
  onToggle,
  onReply,
  onShown,
}: {
  m: PartnerMessage;
  partner: string;
  original: { open: boolean; loading: boolean; text?: ExportText; error?: string };
  onToggle: () => void;
  onReply: () => void;
  onShown: () => void;
}) {
  const ref = useShown(m.status === "delivered", onShown);
  const text = plain(m.text);
  const orig = original.text === undefined ? undefined : plain(original.text);
  return (
    <li className="feed__item" data-direction="incoming" data-id={m.id} data-status={m.status}>
      <article className="partner-card" ref={ref} aria-label={`Сообщение от партнёра, ${formatMoment(m.sent_at)}`}>
        <div className="partner-card__head">
          <span>
            От {partner} · {formatMoment(m.sent_at)} · <b>{INCOMING_STATUS[m.status]}</b>
          </span>
          {m.is_adapted && (
            <span className="badge" data-adapted>
              <span aria-hidden="true">✎ </span>адаптировано
            </span>
          )}
        </div>
        <p className={text === null ? "partner-card__text muted" : "partner-card__text"} data-delivered>
          {text ?? UNAVAILABLE}
        </p>
        {m.harsh_tone_warning && (
          <p className="small" data-harsh>
            <span aria-hidden="true">! </span>В оригинале резкий тон.
          </p>
        )}
        {m.is_adapted && (
          <p className="small muted">
            Агент смягчил форму, но не смысл. Оригинал — как его написал(а) и одобрил(а) {partner} — можно открыть.
          </p>
        )}
        {original.open && original.text !== undefined && (
          <div className="original" data-original>
            <span className="original__label">Оригинал — как написал(а) и одобрил(а) {partner}</span>
            <span className={orig === null ? "original__text muted" : "original__text"}>
              {orig ?? "Текст оригинала недоступен: его не удалось расшифровать."}
            </span>
          </div>
        )}
        {original.error && <Notice kind="error">{original.error}</Notice>}
        <div className="btn-row">
          {m.is_adapted && (
            <button
              type="button"
              className="btn btn--ghost"
              aria-expanded={original.open}
              aria-busy={original.loading || undefined}
              disabled={original.loading}
              onClick={onToggle}
            >
              {original.loading ? "Открываем оригинал…" : original.open ? "Скрыть оригинал" : "Показать оригинал"}
            </button>
          )}
          <button type="button" className="btn btn--fill" onClick={onReply}>
            Ответить с агентом
          </button>
        </div>
      </article>
    </li>
  );
}

type Load = { kind: "loading" } | { kind: "error"; text: string } | { kind: "ready" };

/**
 * Сообщения пары (ФТ-09…ФТ-11, ТЗ §4.4, §8): отправленные — свой оригинал и статус подписью, полученные — белая
 * карточка с красной линией слева, пометка «адаптировано» подписью, «В оригинале резкий тон», «Показать оригинал»
 * (только по нажатию), «Ответить с агентом». Сюда попадает только то, что отправлено кнопкой «Отправить»: личные
 * разговоры с агентами в ленте не появляются (принцип 4).
 */
export function Messages() {
  const { api, me, couple, push } = useApp();
  const tg = useTelegram();
  const [items, setItems] = useState<PartnerMessage[]>([]);
  const [load, setLoad] = useState<Load>({ kind: "loading" });
  const [cursor, setCursor] = useState<string | null>(null);
  const [older, setOlder] = useState<{ loading: boolean; error: string | null }>({ loading: false, error: null });
  const [restarted, setRestarted] = useState(false);
  /** «Отправить снова» ответило 404: сообщения больше нет в ленте — пояснение над обновлённой лентой. */
  const [gone, setGone] = useState<string | null>(null);
  const [contacts, setContacts] = useState<HelpShown | null>(null);
  const [originals, setOriginals] = useState<Record<string, { open: boolean; loading: boolean; error?: string }>>({});
  /** Нерасшифрованные оригиналы — только на время экрана (в кеш сессии не попадают). */
  const [originalText, setOriginalText] = useState<Record<string, ExportText>>({});
  const [resends, setResends] = useState<Record<string, ResendState>>({});
  /** «Отправить снова», которые идут сейчас: второе нажатие (двойное касание) не шлёт второй запрос. */
  const resending = useRef(new Set<string>());
  /** Итог «Отправить снова» для экранного диктора и при 404 (лента обновлена). */
  const [resendLive, setResendLive] = useState("");
  const alive = useRef(true);
  const partner = me.partner_name ?? "партнёр";

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const first = useCallback(() => {
    setLoad({ kind: "loading" });
    api.coupleMessages({ limit: FEED_PAGE }).then(
      (p) => {
        if (!alive.current) return;
        setItems(p.items);
        setCursor(p.next_cursor ?? null);
        setLoad({ kind: "ready" });
      },
      (e: unknown) => {
        if (alive.current) setLoad({ kind: "error", text: errText(e, "coupleMessages") });
      },
    );
  }, [api]);

  useEffect(() => {
    first();
  }, [first]);

  // Остановленное безопасностью — протокол помощи с контактами и пометкой о проверке списка (`GET /help`, Б-110;
  // без них — 112 всегда).
  const needContacts = items.some((m) => m.status === "withheld" && m.withheld_reason === "safety");
  useEffect(() => {
    if (!needContacts || contacts !== null) return;
    let current = true;
    api.help().then(
      (h) => current && setContacts({ contacts: h.contacts, note: helpNote(h.verified_by_operator, h.unverified_note) }),
      () => current && setContacts({ contacts: [], note: null }),
    );
    return () => {
      current = false;
    };
  }, [needContacts, contacts, api]);

  const loadOlder = async () => {
    if (!cursor || older.loading) return;
    setOlder({ loading: true, error: null });
    try {
      const p = await api.coupleMessages({ cursor, limit: FEED_PAGE });
      if (!alive.current) return;
      setItems((prev) => {
        const seen = new Set(prev.map((m) => m.id));
        return [...prev, ...p.items.filter((m) => !seen.has(m.id))];
      });
      setCursor(p.next_cursor ?? null);
      setOlder({ loading: false, error: null });
    } catch (e) {
      if (!alive.current) return;
      if (e instanceof ApiError && e.status === 422) {
        // Курсор больше не принимается (смена ключа сервера): лента — с первой страницы, курсор не повторяется.
        setOlder({ loading: false, error: null });
        setRestarted(true);
        first();
        return;
      }
      setOlder({ loading: false, error: errText(e, "coupleMessages") });
    }
  };

  const toggleOriginal = async (m: PartnerMessage) => {
    tg.impact("light");
    const cur = originals[m.id];
    if (cur?.loading) return;
    if (cur?.open) {
      setOriginals((o) => ({ ...o, [m.id]: { open: false, loading: false } }));
      return;
    }
    // Уже открытый в этой сессии оригинал — без нового запроса.
    if (couple.originals.has(m.id)) {
      setOriginals((o) => ({ ...o, [m.id]: { open: true, loading: false } }));
      return;
    }
    setOriginals((o) => ({ ...o, [m.id]: { open: false, loading: true } }));
    try {
      const text = await api.messageOriginal(m.id);
      // Нерасшифрованный оригинал не кешируется: сервер не засчитал просмотр, следующий показ спросит снова.
      if (typeof text === "string") couple.originals.set(m.id, text);
      if (!alive.current) return;
      setOriginalText((t) => ({ ...t, [m.id]: text }));
      setOriginals((o) => ({ ...o, [m.id]: { open: true, loading: false } }));
    } catch (e) {
      if (!alive.current) return;
      tg.notify("error");
      setOriginals((o) => ({ ...o, [m.id]: { open: false, loading: false, error: errText(e, "messageOriginal") } }));
    }
  };

  /**
   * «Отправить снова» (Б-86): тот же одобренный текст снова в конвейер. Только по нажатию; пока запрос идёт, повторное
   * нажатие ничего не шлёт. 202 — статус из ответа («Обрабатывается»); 409 `not_resendable` — подпись и «Подготовить
   * заново»; 404 — сообщения больше нет в ленте: лента загружается заново; 429 — дневной лимит отправок (АР-61):
   * подпись со сроком и строка о помощи, кнопки нет до нового открытия ленты; прочие ошибки — подпись, кнопка
   * остаётся (повтор безопасен: сервер ставит сообщение один раз).
   */
  const resend = async (m: PartnerMessage) => {
    if (resending.current.has(m.id)) return;
    resending.current.add(m.id);
    tg.impact("light");
    setResends((r) => ({ ...r, [m.id]: { busy: true } }));
    setResendLive("Отправляем снова…");
    try {
      const fresh = await api.messageResend(m.id);
      if (!alive.current) return;
      tg.notify("success");
      setItems((prev) => prev.map((x) => (x.id === m.id ? fresh : x)));
      setResends((r) => {
        const next = { ...r };
        delete next[m.id];
        return next;
      });
      setResendLive(`Сообщение снова отправлено: ${OUTGOING_STATUS[fresh.status]}.`);
    } catch (e) {
      if (!alive.current) return;
      tg.notify("error");
      const text = errText(e, "messageResend");
      if (e instanceof ApiError && e.status === 404) {
        setResends((r) => {
          const next = { ...r };
          delete next[m.id];
          return next;
        });
        setResendLive(text);
        setGone(text);
        first();
        return;
      }
      const notResendable = e instanceof ApiError && e.code === "not_resendable";
      // Дневной лимит: сегодня повтор не поможет — кнопка не предлагается; сообщение остаётся в ленте как было.
      const limited = e instanceof ApiError && isDailyLimit(e.code, "messageResend");
      setResends((r) => ({ ...r, [m.id]: { busy: false, error: text, notResendable, limited } }));
      setResendLive("");
    } finally {
      resending.current.delete(m.id);
    }
  };

  const reply = (m: PartnerMessage) => {
    tg.impact("light");
    couple.setReply({ id: m.id, sentAt: m.sent_at });
    push({ name: "chat" });
  };

  const markShown = (m: PartnerMessage) =>
    markRead(couple, api, m.id, () => {
      if (alive.current) setItems((prev) => prev.map((x) => (x.id === m.id && x.status === "delivered" ? { ...x, status: "read" } : x)));
    });

  // На экране — от старых к новым (сервер отдаёт от новых к старым).
  const shown = [...items].reverse();

  return (
    <section data-screen="messages">
      <Heading>Сообщения пары</Heading>
      <p className="small muted">
        Здесь только то, что вы с партнёром отправили друг другу кнопкой «Отправить». Разговоры с агентами сюда не
        попадают.
      </p>
      {load.kind === "loading" && <Loading>Загружаем сообщения…</Loading>}
      {load.kind === "error" && (
        <>
          <Notice kind="error">{load.text}</Notice>
          <button type="button" className="btn btn--block btn--ghost" onClick={first}>
            Загрузить снова
          </button>
        </>
      )}
      {gone && load.kind === "ready" && <Notice>{gone}</Notice>}
      {restarted && load.kind === "ready" && (
        <p className="small muted" role="status">
          Ленту пришлось загрузить заново — более ранние сообщения можно открыть снова.
        </p>
      )}
      {load.kind === "ready" && cursor && (
        <button
          type="button"
          className="btn btn--block btn--text"
          disabled={older.loading}
          aria-busy={older.loading || undefined}
          onClick={() => void loadOlder()}
        >
          {older.loading ? "Загружаем более ранние…" : "Показать более ранние"}
        </button>
      )}
      {older.error && <Notice kind="error">{older.error}</Notice>}
      {load.kind === "ready" && items.length === 0 && (
        <div className="empty" data-empty>
          {me.has_active_couple ? (
            <>
              <p>
                <b>Пока сообщений нет</b>
              </p>
              <p className="small">
                Когда кто-то из вас подготовит сообщение с агентом и нажмёт «Отправить», оно появится здесь.
              </p>
            </>
          ) : (
            <>
              <p>
                <b>Пары сейчас нет</b>
              </p>
              <p className="small">
                После выхода из пары обмен сообщениями прекращается и лента пуста. Сообщения прежней пары есть в
                выгрузке твоих данных.
              </p>
            </>
          )}
        </div>
      )}
      {load.kind === "ready" && items.length > 0 && (
        <ol className="feed" aria-label="Сообщения пары">
          {shown.map((m) =>
            m.direction === "outgoing" ? (
              <Outgoing
                key={m.id}
                m={m}
                contacts={contacts}
                resend={resends[m.id]}
                onHelp={() => push({ name: "help" })}
                onChat={() => push({ name: "chat" })}
                onResend={() => void resend(m)}
              />
            ) : (
              <Incoming
                key={m.id}
                m={m}
                partner={partner}
                original={{
                  open: originals[m.id]?.open ?? false,
                  loading: originals[m.id]?.loading ?? false,
                  error: originals[m.id]?.error,
                  text: originalText[m.id] ?? couple.originals.get(m.id),
                }}
                onToggle={() => void toggleOriginal(m)}
                onReply={() => reply(m)}
                onShown={() => markShown(m)}
              />
            ),
          )}
        </ol>
      )}
      <div className="visually-hidden" role="status" aria-live="polite" data-resend-live>
        {resendLive}
      </div>
    </section>
  );
}

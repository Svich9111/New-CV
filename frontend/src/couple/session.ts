import type { DraftResult } from "../api/couple";
import type { Draft, ExportText } from "../api/types";

/**
 * Черновик на экране (задача 3.4). Живёт только в памяти сессии Mini App — ни в localStorage, ни в sessionStorage,
 * ни в адресе (как `ChatSession` 2.2). После перезапуска приложения незавершённый черновик находит экран черновика —
 * `GET /drafts?status=draft` (АР-58 п.3, «Заметки A4 (раунд 4)» карточки 3.4).
 */
export interface DraftMemory {
  /** Черновик сервера, который видел автор: текст и версия — то, что подтверждает «Отправить». */
  draft: Draft;
  /** Текст в поле правки (правка автора). Совпадает с `draft.text`, пока автор не правил. */
  text: string;
  /**
   * Правка автора, которую заменил актуальный текст после 409 `version_conflict` (ничего не отправлено):
   * автор может вернуть её одним нажатием — правка не теряется (§10).
   */
  lostEdit: string | null;
}

/**
 * Ответ на конкретное входящее («Ответить с агентом», АР-56, АР-58, Б-8, Б-30): id сообщения хранится у контекста
 * ответа, а не общим флагом — второе «Ответить с агентом» заменяет его id второго сообщения. Реплики чата в этом режиме
 * несут id (`about_message_id`); после перезапуска режим восстанавливается по последней своей реплике (`restoreReply`).
 */
export interface ReplyContext {
  id: string;
  /** Когда сообщение отправлено (для подписи «Ответ на сообщение от …»). */
  sentAt: string;
}

/** Состояние пары на время сессии Mini App: черновик, контекст ответа, показанные оригиналы, отметки «прочитано». */
export class CoupleSession {
  draft: DraftMemory | null = null;
  reply: ReplyContext | null = null;
  /** Сколько раз за сессию менялся контекст ответа: восстановление после перезапуска не спорит с человеком. */
  replySeq = 0;
  /** Восстановление режима ответа по истории чата уже начато (один раз за сессию). */
  replyRestoreTried = false;
  /**
   * Черновики, закрытые в этой сессии кризисным протоколом на «Другом варианте»: сервер их не меняет (статус `draft`),
   * но экран их больше не предлагает — ни из памяти, ни из `GET /drafts` (ТЗ §9.3).
   */
  readonly closedDrafts = new Set<string>();
  /**
   * Идущее открытие черновика (`GET /drafts?status=draft`, затем при необходимости `POST /drafts`): повторное открытие
   * экрана (в том числе двойной запуск эффекта в StrictMode) ждёт этот же запрос, а не создаёт второй черновик.
   * `resumed` — показан найденный незавершённый черновик, а не новый.
   */
  creating: { replyTo: string | null; promise: Promise<DraftResult & { resumed?: boolean }> } | null = null;
  /** Оригиналы, уже открытые в этой сессии: повторное «Показать оригинал» — без нового запроса. */
  readonly originals = new Map<string, ExportText>();
  /** Полученные, для которых `read` уже принят сервером: одна отметка на сообщение. */
  readonly readDone = new Set<string>();
  /** Отметки «прочитано», которые идут прямо сейчас (второй показ не шлёт второй запрос). */
  readonly readPending = new Set<string>();
  private readonly listeners = new Set<() => void>();

  subscribe = (fn: () => void): (() => void) => {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  };

  /** Версия состояния — для `useSyncExternalStore`: меняется на каждое изменение. */
  private version = 0;
  getVersion = (): number => this.version;

  changed(): void {
    this.version += 1;
    for (const fn of [...this.listeners]) fn();
  }

  setReply(reply: ReplyContext | null): void {
    this.reply = reply;
    this.replySeq += 1;
    this.changed();
  }

  setDraft(draft: DraftMemory | null): void {
    this.draft = draft;
    this.changed();
  }
}

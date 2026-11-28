import type { Api } from "../api/client";
import type { CoupleSession } from "./session";

/** Сколько сообщений ленты смотреть, восстанавливая режим ответа. */
export const RESTORE_PAGE = 30;

/**
 * Восстановить режим «Ответить с агентом» после перезапуска приложения (Б-30, АР-58; правило — «Заметки A4 (раунд 4)»
 * карточки 3.4). Контекст ответа живёт только в памяти сессии; на сервере остаётся `about_message_id` у реплик чата.
 *
 * Правило: режим восстанавливается по **последней своей** сохранённой реплике (`about` — её входящее). Она отражает
 * режим, в котором человек был, когда писал последний раз: вышел из режима или перешёл к другому входящему — следующая
 * реплика ушла без id или с другим. Режим не восстанавливается, если:
 * - в этой сессии контекст ответа уже менялся (человек сам выбрал или снял его — с ним не спорим);
 * - в этой сессии уже отправлена реплика (`sentInSession`) — в том числе пока восстановление ждёт ленту (A8-0022-2):
 *   последняя своя реплика тогда уже не та, по которой считали `about`;
 * - входящего нет на первой странице ленты (пара распалась, сообщение недоступно или давнее — разговор, скорее всего,
 *   уже о другом) или оно уже `answered`;
 * - ответ на него уже отправлен кнопкой «Отправить» (в ленте есть своё сообщение с `reply_to_id` = этому входящему):
 *   после отправки ответа клиент сам снимает режим.
 * Ошибка ленты — молча, без режима (обычная реплика ничего не ломает). Ничего не отправляется: только подпись «Ответ на
 * сообщение партнёра…» и кнопка «Подготовить ответ», которые человек может снять «Не отвечать на него».
 */
export async function restoreReply(
  couple: CoupleSession,
  api: Api,
  about: string | null,
  sentInSession: () => boolean = () => false,
): Promise<void> {
  if (couple.replyRestoreTried) return;
  couple.replyRestoreTried = true;
  const stale = (): boolean => couple.reply !== null || couple.replySeq !== 0 || sentInSession();
  if (about === null || stale()) return;
  let items;
  try {
    items = (await api.coupleMessages({ limit: RESTORE_PAGE })).items;
  } catch {
    return;
  }
  // Пока шёл запрос, человек сам выбрал входящее, снял режим или отправил реплику — его выбор остаётся.
  if (stale()) return;
  const id = about.toLowerCase();
  const m = items.find((x) => x.direction === "incoming" && x.id.toLowerCase() === id);
  if (!m || m.status === "answered") return;
  if (items.some((x) => x.direction === "outgoing" && x.reply_to_id?.toLowerCase() === id)) return;
  couple.setReply({ id: m.id, sentAt: m.sent_at });
}

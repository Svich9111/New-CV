/**
 * Помощь (`GET /help`, Б-110, АР-60): список служб помощи и признак проверки списка оператором (АР-33).
 *
 * Пока список не проверен, сервер отдаёт `verified_by_operator: false` и `unverified_note` — короткую пометку для
 * человека; клиент показывает её рядом с контактами — на экране «Помощь», в кризисе чата и черновика. Пометка ничего
 * не скрывает: контакты и 112 остаются на месте.
 */
import type { HelpContactList } from "./types";

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";

/** Предел пометки по контракту (`unverified_note`: 1–300 символов Unicode, как считает JSON Schema). */
export const HELP_NOTE_MAX = 300;

const noteLength = (s: string): number => [...s].length;
/** `unverified_note` по контракту: `null` или строка 1–300 символов. */
const isNoteField = (v: unknown): boolean => v === null || (isStr(v) && noteLength(v) >= 1 && noteLength(v) <= HELP_NOTE_MAX);

const LIST_KEYS = new Set(["contacts", "verified_by_operator", "unverified_note"]);

/**
 * `HelpContactList` строго по контракту: ровно три поля (`additionalProperties: false`), `contacts` — массив из ≥ 1
 * записи, `verified_by_operator` — булево, `unverified_note` — `null` или строка 1–300 символов; у проверенного списка
 * пометки нет (`null`) — иначе признак и пометка противоречат друг другу, и ответ отвергается целиком (экран покажет
 * запасной 112). Отдельные записи списка проверяет экран (`helpList`): неверные отбрасываются (A8-1.5-D7).
 */
export function isHelpContactList(v: unknown): v is HelpContactList {
  return (
    isObject(v) &&
    Object.keys(v).every((k) => LIST_KEYS.has(k)) &&
    Array.isArray(v.contacts) &&
    v.contacts.length >= 1 &&
    typeof v.verified_by_operator === "boolean" &&
    "unverified_note" in v &&
    isNoteField(v.unverified_note) &&
    !(v.verified_by_operator === true && v.unverified_note !== null)
  );
}

/**
 * Пометка для показа рядом с контактами: только если сервер явно сказал, что список не проверен
 * (`verified_by_operator === false`), и дал непустую пометку по контракту. Проверенный список, `null`, поле не того
 * вида — пометки нет (текст пометки — серверный, клиент своего не придумывает).
 */
export function helpNote(verified: unknown, note: unknown): string | null {
  if (verified !== false || !isStr(note) || !isNoteField(note)) return null;
  const t = note.trim();
  return t.length > 0 ? t : null;
}

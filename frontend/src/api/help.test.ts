/**
 * Б-110 (АР-60): `GET /help` → `HelpContactList` — строгая проверка ответа, пометка «список не проверен» и отказ от
 * устаревшего `GET /help/contacts`. Данные выдуманные.
 */
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { Api, ApiError } from "./client";
import { HELP_NOTE_MAX, helpNote, isHelpContactList } from "./help";
import { CONTACTS, FakeServer, HELP, HELP_NOTE, HELP_VERIFIED } from "../test/fakeApi";
import { INIT_DATA } from "../test/fakeTelegram";

const strip = (v: Record<string, unknown>) => {
  for (const k of Object.keys(v)) if (v[k] === undefined) delete v[k];
  return v;
};

describe("isHelpContactList — строго по контракту", () => {
  test.each([
    ["непроверенный с пометкой", HELP],
    ["проверенный без пометки", HELP_VERIFIED],
    ["непроверенный без пометки (контракт допускает)", { ...HELP, unverified_note: null }],
    ["пометка ровно 300 символов Unicode (эмодзи — один символ)", { ...HELP, unverified_note: "😀".repeat(HELP_NOTE_MAX) }],
    ["записи списка не проверяются здесь (их отбрасывает экран)", { ...HELP, contacts: [{ name: 1 }] }],
  ])("верный: %s", (_n, v) => expect(isHelpContactList(v)).toBe(true));

  test.each([
    ["старый вид — массив (`/help/contacts`)", CONTACTS],
    ["null", null],
    ["строка", "ok"],
    ["пустой список", { ...HELP, contacts: [] }],
    ["contacts не массив", { ...HELP, contacts: { 0: CONTACTS[0] } }],
    ["нет contacts", { ...HELP, contacts: undefined }],
    ["нет verified_by_operator", { ...HELP, verified_by_operator: undefined }],
    ["verified_by_operator строкой", { ...HELP, verified_by_operator: "false" }],
    ["verified_by_operator null", { ...HELP, verified_by_operator: null }],
    ["нет unverified_note", { ...HELP, unverified_note: undefined }],
    ["unverified_note пустая", { ...HELP, unverified_note: "" }],
    ["unverified_note длиннее 300", { ...HELP, unverified_note: "😀".repeat(HELP_NOTE_MAX + 1) }],
    ["unverified_note числом", { ...HELP, unverified_note: 1 }],
    ["проверенный список с пометкой (противоречие)", { ...HELP_VERIFIED, unverified_note: HELP_NOTE }],
    ["лишнее поле (additionalProperties: false)", { ...HELP, note: "внутренняя пометка оператора" }],
  ])("неверный: %s", (_n, v) => {
    const body = v !== null && typeof v === "object" && !Array.isArray(v) ? strip({ ...v }) : v;
    expect(isHelpContactList(body)).toBe(false);
  });
});

describe("helpNote — пометка только при verified_by_operator === false", () => {
  test("показывается: непроверенный список с пометкой (края без пробелов)", () => {
    expect(helpNote(false, HELP_NOTE)).toBe(HELP_NOTE);
    expect(helpNote(false, `\n ${HELP_NOTE} `)).toBe(HELP_NOTE);
  });
  test.each([
    ["проверенный список", true, null],
    ["проверенный, но с пометкой", true, HELP_NOTE],
    ["пометка null", false, null],
    ["пометка из пробелов", false, "   "],
    ["пометка длиннее 300", false, "я".repeat(HELP_NOTE_MAX + 1)],
    ["признак не булево", "false", HELP_NOTE],
    ["признака нет", undefined, HELP_NOTE],
    ["пометка не строка", false, { text: HELP_NOTE }],
  ])("не показывается: %s", (_n, verified, note) => expect(helpNote(verified, note)).toBeNull());
});

describe("Api.help — GET /help", () => {
  const apiFor = (server: FakeServer) => new Api({ initData: () => INIT_DATA, fetch: server.fetch });

  test("публичный путь, без Authorization; тело — HelpContactList без изменений", async () => {
    const server = new FakeServer();
    await expect(apiFor(server).help()).resolves.toEqual(HELP);
    expect(server.calls("GET", "/help")).toHaveLength(1);
    expect(server.calls("GET", "/help")[0].auth).toBeNull();
    expect(server.log.some((l) => l.path === "/help/contacts")).toBe(false);
  });

  test.each([
    ["массив старого вида", CONTACTS],
    ["лишнее поле", { ...HELP, extra: 1 }],
    ["нет пометки", { contacts: CONTACTS, verified_by_operator: false }],
    ["проверенный с пометкой", { ...HELP_VERIFIED, unverified_note: HELP_NOTE }],
  ])("нарушение контракта (%s) — ApiError bad_response", async (_n, body) => {
    const server = new FakeServer().inject("GET", "/help", 200, body);
    const e = await apiFor(server)
      .help()
      .then(
        () => null,
        (x: unknown) => x,
      );
    expect(e).toBeInstanceOf(ApiError);
    expect(e).toMatchObject({ code: "bad_response" });
  });
});

describe("Заглушка и сервер — одна пометка", () => {
  test("HELP_NOTE заглушки совпадает с `unverified_note` в backend/app/help_contacts.json", () => {
    const cfg = JSON.parse(readFileSync(join(__dirname, "..", "..", "..", "backend/app/help_contacts.json"), "utf8")) as {
      verified_by_operator: boolean;
      unverified_note: string | null;
    };
    expect(cfg.verified_by_operator).toBe(false);
    expect(cfg.unverified_note).toBe(HELP_NOTE);
  });
});

describe("Устаревший GET /help/contacts клиент не вызывает (Б-110)", () => {
  /** Все исходники клиента, кроме тестов и сгенерированных типов (в `schema.d.ts` путь остаётся до удаления A1). */
  function sources(dir: string): string[] {
    return readdirSync(dir).flatMap((n) => {
      const p = join(dir, n);
      if (statSync(p).isDirectory()) return n === "test" ? [] : sources(p);
      return /\.(ts|tsx)$/.test(n) && !/\.test\.tsx?$/.test(n) && n !== "schema.d.ts" ? [p] : [];
    });
  }

  test("ни одной строки пути `/help/contacts` в коде клиента", () => {
    const hits = sources(join(__dirname, "..")).filter((p) => /["'`]\/help\/contacts/.test(readFileSync(p, "utf8")));
    expect(hits).toEqual([]);
  });
});

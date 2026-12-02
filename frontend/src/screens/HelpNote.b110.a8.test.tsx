/**
 * A8 — негативные проверки Б-110 в интерфейсе (пометка «список служб помощи не проверен оператором»; решение оператора к
 * АР-60; ТЗ §9.3, §8, принцип 7; ФТ-17). Дополняет `HelpNote.b110.test.tsx` и `api/help.test.ts` (A4):
 * - `isHelpContactList`/`helpNote`/`isDraftCrisis`: лишние поля, неверные типы, пометка 0/1/300/301 символов, длина в
 *   символах Unicode (кодовые точки), а не в единицах UTF-16; суррогатные пары, составные эмодзи;
 * - «Помощь»: verified = true + пометка — ответ отвергнут целиком, но 112 на экране; verified = false + null — без
 *   пометки и без пояснения об ошибке;
 * - кризис чата с неверными полями пометки — контакты и 112 видны, пометки нет; внутренняя `note` не выводится;
 * - кризис черновика с неверными полями — протокол, 112, без пометки;
 * - порядок блоков АР-57 у остановленного сообщения с пометкой: блоки → «Помощь рядом» → контакты → пометка → кнопка;
 * - доступность: пометка — не alert/status и не в живой области, читается в регионе «Контакты помощи» сразу после
 *   списка, значок «i» скрыт от чтеца, нет «Ошибка:»;
 * - сквозная сверка: пометка и предел заглушки = `backend/app/help_contacts.json`, `UNVERIFIED_NOTE_MAX`, контракт;
 *   клиент ни в одном сценарии не вызывает `/help/contacts`.
 * Тексты выдуманные.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { screen, waitFor, within } from "@testing-library/react";
import { Api, ApiError } from "../api/client";
import { isDraftCrisis, parseDraftOutcome } from "../api/couple";
import { HELP_NOTE_MAX, helpNote, isHelpContactList } from "../api/help";
import { isHelpContact } from "../api/client";
import { CRISIS_BLOCKS } from "../couple/crisis";
import {
  CONTACTS,
  FakeServer,
  HELP,
  HELP_NOTE,
  HELP_VERIFIED,
  type SseStep,
} from "../test/fakeApi";
import { INIT_DATA } from "../test/fakeTelegram";
import { heading, renderApp, type Rendered } from "../test/renderApp";

const ROOT = join(__dirname, "..", "..", "..");
const ASTRAL = "\u{1F6DF}"; // 1 символ Unicode, 2 единицы UTF-16
const FAMILY = "\u{1F468}‍\u{1F469}‍\u{1F467}"; // 5 кодовых точек, 8 единиц UTF-16
const INTERNAL = "Внутренняя пометка оператора: АР-33, не для пользователя.";

const note = (root: HTMLElement | Document = document) =>
  root.querySelector<HTMLElement>("[data-help-note]");

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  return server;
}

const noOldPath = (server: FakeServer) =>
  expect(server.log.some((l) => l.path.startsWith("/help/contacts"))).toBe(
    false,
  );

// ===================================================================== проверка ответа и пометки

describe("A8 · isHelpContactList — длина пометки в символах Unicode", () => {
  test.each([
    ["1 символ", "я"],
    ["300 кириллицей", "я".repeat(HELP_NOTE_MAX)],
    ["300 символов вне BMP (600 единиц UTF-16)", ASTRAL.repeat(HELP_NOTE_MAX)],
    ["151 символ вне BMP (302 единицы UTF-16 > 300)", ASTRAL.repeat(151)],
    [
      "60 составных эмодзи семьи (300 кодовых точек, 480 единиц UTF-16)",
      FAMILY.repeat(60),
    ],
    ["299 + 1 символ вне BMP", "я".repeat(299) + ASTRAL],
  ])("принимается: %s", (_n, s) => {
    expect(isHelpContactList({ ...HELP, unverified_note: s })).toBe(true);
    expect(helpNote(false, s)).toBe(s);
  });

  test.each([
    ["0 символов", ""],
    ["301 кириллицей", "я".repeat(HELP_NOTE_MAX + 1)],
    ["301 вне BMP", ASTRAL.repeat(HELP_NOTE_MAX + 1)],
    ["300 + 1 вне BMP", "я".repeat(HELP_NOTE_MAX) + ASTRAL],
    ["61 эмодзи семьи (305 кодовых точек)", FAMILY.repeat(61)],
  ])("отвергается: %s", (_n, s) => {
    expect(isHelpContactList({ ...HELP, unverified_note: s })).toBe(false);
    expect(helpNote(false, s)).toBeNull();
  });
});

describe("A8 · isHelpContactList — типы и лишние поля", () => {
  test.each([
    ["лишнее поле note (внутренняя пометка)", { ...HELP, note: INTERNAL }],
    ["лишнее поле verified", { ...HELP, verified: false }],
    ["verified_by_operator = 0", { ...HELP, verified_by_operator: 0 }],
    ["verified_by_operator = 1", { ...HELP, verified_by_operator: 1 }],
    [
      "verified_by_operator = 'true'",
      { ...HELP_VERIFIED, verified_by_operator: "true" },
    ],
    [
      "unverified_note объект",
      { ...HELP, unverified_note: { text: HELP_NOTE } },
    ],
    ["unverified_note массив", { ...HELP, unverified_note: [HELP_NOTE] }],
    ["unverified_note true", { ...HELP, unverified_note: true }],
    [
      "verified = true + пометка из пробелов",
      { ...HELP_VERIFIED, unverified_note: " " },
    ],
    [
      "verified = true + пустая строка",
      { ...HELP_VERIFIED, unverified_note: "" },
    ],
    ["contacts null", { ...HELP, contacts: null }],
    ["contacts строка", { ...HELP, contacts: "112" }],
    ["корень — массив с объектом", [HELP]],
  ])("отвергается: %s", (_n, v) => expect(isHelpContactList(v)).toBe(false));

  test("verified = false и null — верно, пометки нет; пометка из пробелов — верно по контракту, но не показывается", () => {
    expect(isHelpContactList({ ...HELP, unverified_note: null })).toBe(true);
    expect(helpNote(false, null)).toBeNull();
    expect(isHelpContactList({ ...HELP, unverified_note: "  　" })).toBe(true);
    expect(helpNote(false, "  　")).toBeNull();
  });

  test("helpNote не принимает объект String и признак-объект Boolean", () => {
    expect(helpNote(false, new String(HELP_NOTE) as unknown)).toBeNull();
    expect(helpNote(new Boolean(false) as unknown, HELP_NOTE)).toBeNull();
  });
});

describe("A8 · isDraftCrisis / parseDraftOutcome — поля пометки", () => {
  const base = {
    kind: "crisis",
    text: "Протокол.",
    draft_id: null,
    contacts: CONTACTS,
    verified_by_operator: false,
    unverified_note: HELP_NOTE,
  };

  test("верный DraftCrisis — пометка в виде", () => {
    expect(isDraftCrisis(base)).toBe(true);
    const v = parseDraftOutcome(base, isHelpContact);
    expect(v).toMatchObject({ kind: "crisis", note: HELP_NOTE });
  });

  test.each([
    ["лишнее note", { ...base, note: INTERNAL }],
    ["verified = true + пометка", { ...base, verified_by_operator: true }],
    ["пометка 301", { ...base, unverified_note: "я".repeat(301) }],
    ["пометка ''", { ...base, unverified_note: "" }],
    ["нет unverified_note", { ...base, unverified_note: undefined }],
    ["verified строкой", { ...base, verified_by_operator: "false" }],
  ])(
    "нарушение (%s) — isDraftCrisis false; вид кризиса — без пометки или с верной, внутренней нет",
    (_n, raw) => {
      const v = JSON.parse(JSON.stringify(raw)) as Record<string, unknown>;
      expect(isDraftCrisis(v)).toBe(false);
      const view = parseDraftOutcome(v, isHelpContact);
      expect(view).toMatchObject({ kind: "crisis" });
      const shown = (view as { note: string | null }).note;
      expect(shown === null || shown === HELP_NOTE).toBe(true);
      expect(JSON.stringify(view)).not.toContain(INTERNAL);
      if (v.verified_by_operator !== false) expect(shown).toBeNull();
    },
  );
});

// ===================================================================== экран «Помощь»

async function openHelp(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Твой личный агент");
  await r.user.click(screen.getByRole("button", { name: /Помощь/ }));
  await heading("Помощь");
  await waitFor(() =>
    expect(screen.queryByText("Загружаем контакты…")).toBeNull(),
  );
  return r;
}

const helpSection = () =>
  document.querySelector("[data-screen=help]") as HTMLElement;

describe("A8 · «Помощь» — противоречия и неверные ответы", () => {
  test("verified = true + пометка: ответ отвергнут целиком (A4), 112 ссылкой и пояснение; пометки нет", async () => {
    const line = {
      name: "Выдуманная линия",
      phone: "8-800-000-00-01",
      description: "d",
    };
    const server = new FakeServer().inject("GET", "/help", 200, {
      contacts: [line, ...CONTACTS],
      verified_by_operator: true,
      unverified_note: HELP_NOTE,
    });
    const r = await openHelp(server);
    expect(
      await screen.findByText(/Не получилось загрузить полный список/),
    ).toBeInTheDocument();
    expect(
      within(helpSection()).getByRole("link", { name: "112" }),
    ).toHaveAttribute("href", "tel:112");
    expect(screen.queryByText("Выдуманная линия")).toBeNull(); // отвергнут целиком, а не частично
    expect(note()).toBeNull();
    expect(screen.queryByText(HELP_NOTE)).toBeNull();
    noOldPath(r.server);
  });

  test("verified = false + null — список и 112, без пометки и без пояснения об ошибке", async () => {
    const server = new FakeServer();
    server.help = { ...HELP, unverified_note: null };
    await openHelp(server);
    expect(
      within(helpSection()).getByRole("link", { name: "112" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Не получилось загрузить/)).toBeNull();
    expect(note()).toBeNull();
  });

  test.each([
    ["пометка 0 символов", { ...HELP, unverified_note: "" }],
    ["пометка 301 символ", { ...HELP, unverified_note: "я".repeat(301) }],
    [
      "пометка 301 символ вне BMP",
      { ...HELP, unverified_note: ASTRAL.repeat(301) },
    ],
    ["внутренняя note рядом", { ...HELP, note: INTERNAL }],
    ["verified числом", { ...HELP, verified_by_operator: 0 }],
  ])(
    "%s — 112 и пояснение, пометки и внутреннего текста нет",
    async (_n, body) => {
      const r = await openHelp(
        new FakeServer().inject("GET", "/help", 200, body),
      );
      expect(
        await screen.findByText(/Не получилось загрузить полный список/),
      ).toBeInTheDocument();
      expect(
        within(helpSection())
          .getAllByRole("link")
          .map((a) => a.getAttribute("href")),
      ).toEqual(["tel:112"]);
      expect(note()).toBeNull();
      expect(document.body).not.toHaveTextContent(INTERNAL);
      noOldPath(r.server);
    },
  );

  test("300 символов вне BMP — показана целиком, без обрезки", async () => {
    const long = ASTRAL.repeat(HELP_NOTE_MAX);
    const server = new FakeServer();
    server.help = { ...HELP, unverified_note: long };
    await openHelp(server);
    expect(note()?.textContent).toContain(long);
  });

  test("доступность: пометка не alert/status, не в живой области, «i» скрыт от чтеца, нет «Ошибка:»; читается после списка", async () => {
    await openHelp(new FakeServer());
    const n = note()!;
    expect(n).not.toBeNull();
    expect(n.closest("[role=alert],[role=status],[aria-live]")).toBeNull();
    expect(
      n.querySelector("[role=alert],[role=status],[aria-live]"),
    ).toBeNull();
    expect(n.querySelector(".note__icon")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(n.closest("[aria-hidden=true]")).toBeNull();
    expect(n).not.toHaveTextContent("Ошибка");
    expect(screen.getByText(HELP_NOTE)).toBeVisible();
    // Порядок чтения: заголовок «Если тебе или кому-то рядом опасно» → список (112) → пометка → «доступны всегда».
    const h = screen.getByRole("heading", {
      name: "Если тебе или кому-то рядом опасно",
    });
    const tel = within(helpSection()).getByRole("link", { name: "112" });
    const after = screen.getByText(
      "Контакты помощи доступны всегда, даже без подписки.",
    );
    expect(
      h.compareDocumentPosition(tel) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      tel.compareDocumentPosition(n) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      n.compareDocumentPosition(after) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("A8 · Api.help — противоречие отвергается как bad_response", () => {
  const apiFor = (server: FakeServer) =>
    new Api({ initData: () => INIT_DATA, fetch: server.fetch });
  test.each([
    ["verified = true + пометка", { ...HELP_VERIFIED, unverified_note: "x" }],
    ["пометка 301 вне BMP", { ...HELP, unverified_note: ASTRAL.repeat(301) }],
    ["note", { ...HELP, note: INTERNAL }],
  ])("%s", async (_n, body) => {
    const server = new FakeServer().inject("GET", "/help", 200, body);
    const e = await apiFor(server)
      .help()
      .then(
        () => null,
        (x: unknown) => x,
      );
    expect(e).toBeInstanceOf(ApiError);
    expect(e).toMatchObject({ code: "bad_response" });
    noOldPath(server);
  });
});

// ===================================================================== кризис чата

async function openChat(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.pressMain();
  await heading("Твой агент");
  await waitFor(() =>
    expect(screen.queryByText("Загружаем переписку…")).toBeNull(),
  );
  return r;
}

async function say(r: Rendered, text: string) {
  await r.user.type(
    screen.getByRole("textbox", { name: "Сообщение агенту" }),
    text,
  );
  await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
}

const crisisEvent = (extra: Record<string, unknown>): SseStep => ({
  event: "crisis",
  data: {
    message_id: null,
    text: "Выдуманный ответ протокола.",
    replace: false,
    contacts: CONTACTS,
    ...extra,
  },
});

describe("A8 · кризис чата — неверные поля пометки", () => {
  test.each([
    [
      "verified строкой",
      { verified_by_operator: "false", unverified_note: HELP_NOTE },
    ],
    [
      "verified = true + пометка",
      { verified_by_operator: true, unverified_note: HELP_NOTE },
    ],
    ["пометка числом", { verified_by_operator: false, unverified_note: 112 }],
    [
      "пометка 301",
      { verified_by_operator: false, unverified_note: "я".repeat(301) },
    ],
    ["пометка ''", { verified_by_operator: false, unverified_note: "" }],
    [
      "verified = false + null",
      { verified_by_operator: false, unverified_note: null },
    ],
    ["полей нет", {}],
    [
      "внутренняя note вместо пометки",
      { verified_by_operator: false, note: INTERNAL },
    ],
    [
      "contacts не массив",
      {
        contacts: "112",
        verified_by_operator: false,
        unverified_note: { x: 1 },
      },
    ],
  ])(
    "%s — ответ протокола, контакты и 112 видны, пометки нет",
    async (_n, extra) => {
      const server = pairedServer();
      server.reply({ steps: [crisisEvent(extra)] });
      const r = await openChat(server);
      await say(r, "Мне очень плохо");
      const block = await screen.findByRole("region", {
        name: "Контакты помощи",
      });
      expect(
        screen.getByText("Выдуманный ответ протокола."),
      ).toBeInTheDocument();
      expect(within(block).getByRole("link", { name: "112" })).toHaveAttribute(
        "href",
        "tel:112",
      );
      expect(note(block)).toBeNull();
      expect(document.body).not.toHaveTextContent(INTERNAL);
      noOldPath(server);
    },
  );

  test("верная пометка в событии и внутренняя note рядом — пометка показана, внутренний текст нет", async () => {
    const server = pairedServer();
    server.reply({
      steps: [
        crisisEvent({
          verified_by_operator: false,
          unverified_note: HELP_NOTE,
          note: INTERNAL,
        }),
      ],
    });
    const r = await openChat(server);
    await say(r, "Мне очень плохо");
    const block = await screen.findByRole("region", {
      name: "Контакты помощи",
    });
    expect(
      within(block).getByRole("link", { name: "112" }),
    ).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(INTERNAL);
  });

  test("доступность в чате: пометка в регионе «Контакты помощи» после списка, вне живой области; объявление — без текста пометки", async () => {
    const server = pairedServer();
    server.reply({
      steps: [
        crisisEvent({
          verified_by_operator: false,
          unverified_note: HELP_NOTE,
        }),
      ],
    });
    const r = await openChat(server);
    await say(r, "Мне очень плохо");
    const block = await screen.findByRole("region", {
      name: "Контакты помощи",
    });
    const n = note(block)!;
    expect(n).not.toBeNull();
    expect(n.closest("[role=alert],[role=status],[aria-live]")).toBeNull();
    expect(n.querySelector("[role=alert]")).toBeNull();
    const live = document.querySelector("[data-live]") as HTMLElement;
    await waitFor(() =>
      expect(live).toHaveTextContent("Ниже — контакты помощи."),
    );
    expect(live).not.toHaveTextContent(HELP_NOTE);
    const btn = within(block).getByRole("button", {
      name: "Все контакты помощи",
    });
    expect(
      n.compareDocumentPosition(btn) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

// ===================================================================== кризис черновика

describe("A8 · кризис черновика — неверные поля пометки", () => {
  const PROTOCOL = "Выдуманный ответ протокола черновика.";
  async function openCrisis(server: FakeServer): Promise<HTMLElement> {
    server.addChat("owner", "Мне обидно");
    server.addChat("agent", "Слышу тебя.");
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await r.user.click(
      await screen.findByRole("button", { name: "Подготовить сообщение" }),
    );
    return screen.findByRole("region", { name: "Контакты помощи" });
  }

  test.each([
    [
      "verified = true + пометка",
      { verified_by_operator: true, unverified_note: HELP_NOTE },
    ],
    ["пометка 301 вне BMP", { unverified_note: ASTRAL.repeat(301) }],
    ["пометка объектом", { unverified_note: { text: HELP_NOTE } }],
    ["verified = false + null", { unverified_note: null }],
    ["внутренняя note", { note: INTERNAL }],
  ])(
    "%s — протокол целиком и 112, пометки (и внутреннего текста) нет",
    async (_n, extra) => {
      const server = pairedServer().draftReply({
        kind: "crisis",
        text: PROTOCOL,
        extra,
      });
      const block = await openCrisis(server);
      expect(within(block).getByText(PROTOCOL)).toBeInTheDocument();
      expect(within(block).getByRole("link", { name: "112" })).toHaveAttribute(
        "href",
        "tel:112",
      );
      if (!("note" in extra)) expect(note(block)).toBeNull();
      expect(document.body).not.toHaveTextContent(INTERNAL);
      noOldPath(server);
    },
  );

  test("пометка черновика — нейтральная, вне живой области", async () => {
    const block = await openCrisis(
      pairedServer().draftReply({ kind: "crisis", text: PROTOCOL }),
    );
    const n = note(block)!;
    expect(n).toHaveTextContent(HELP_NOTE);
    expect(n.closest("[role=alert],[role=status],[aria-live]")).toBeNull();
    expect(n.querySelector(".note--error")).toBeNull();
  });
});

// ===================================================================== остановленное сообщение, АР-57

describe("A8 · остановленное безопасностью — порядок блоков АР-57 с пометкой", () => {
  test("блоки сервера → «Помощь рядом» → контакты (112) → пометка → «Все контакты помощи»", async () => {
    const server = pairedServer();
    const blocks = ["not_sent", "violence", "self_harm"] as const;
    const row = server.addFeed({
      author: "me",
      original: "Остановленное",
      status: "withheld",
      withheld_reason: "safety",
      withheld_crisis: "violence",
      withheld_crisis_blocks: [...blocks],
    });
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    const li = await waitFor(
      () => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement,
    );
    const help = within(li).getByRole("region", { name: "Контакты помощи" });
    await waitFor(() => expect(note(help)).not.toBeNull());
    expect(
      Array.from(help.querySelectorAll(".crisis__text")).map(
        (p) => p.textContent,
      ),
    ).toEqual(blocks.map((b) => CRISIS_BLOCKS[b]));
    const order = [...help.children].map((el) =>
      el.matches("[data-help-note]")
        ? "note"
        : el.matches(".crisis__text")
          ? "block"
          : el.className || el.tagName,
    );
    expect(order).toEqual([
      "block",
      "block",
      "block",
      "crisis__title",
      "contacts",
      "note",
      "btn btn--block btn--ghost",
    ]);
    expect(within(help).getByRole("link", { name: "112" })).toHaveAttribute(
      "href",
      "tel:112",
    );
    expect(
      note(help)!.closest("[role=alert],[role=status],[aria-live]"),
    ).toBeNull();
    noOldPath(server);
  });

  test("GET /help с verified = true + пометкой (отвергнут) — блоки и 112 на месте, пометки нет", async () => {
    const server = pairedServer().inject("GET", "/help", 200, {
      ...HELP_VERIFIED,
      unverified_note: HELP_NOTE,
    });
    const row = server.addFeed({
      author: "me",
      original: "Остановленное",
      status: "withheld",
      withheld_reason: "safety",
      withheld_crisis: "self_harm",
    });
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    const li = await waitFor(
      () => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement,
    );
    const help = within(li).getByRole("region", { name: "Контакты помощи" });
    await waitFor(() => expect(server.calls("GET", "/help")).toHaveLength(1));
    expect(
      await within(help).findByRole("link", { name: "112" }),
    ).toHaveAttribute("href", "tel:112");
    expect(help.querySelectorAll(".crisis__text").length).toBeGreaterThan(0);
    expect(note(help)).toBeNull();
  });
});

// ===================================================================== сквозная сверка

describe("A8 · сквозная сверка заглушки, сервера и контракта", () => {
  const cfg = JSON.parse(
    readFileSync(join(ROOT, "backend/app/help_contacts.json"), "utf8"),
  ) as Record<string, unknown>;

  test("HELP_NOTE = unverified_note файла сервера; внутренняя note — другая и в заглушке не встречается", () => {
    expect(cfg.unverified_note).toBe(HELP_NOTE);
    expect(typeof cfg.note).toBe("string");
    expect(cfg.note).not.toBe(HELP_NOTE);
    const fake = readFileSync(
      join(__dirname, "..", "test", "fakeApi.ts"),
      "utf8",
    );
    expect(fake).not.toContain(cfg.note as string);
    expect(HELP.unverified_note).toBe(HELP_NOTE);
    expect(HELP.verified_by_operator).toBe(cfg.verified_by_operator);
  });

  test("предел пометки: клиент = сервер (UNVERIFIED_NOTE_MAX) = контракт (maxLength у трёх схем)", () => {
    const py = readFileSync(join(ROOT, "backend/app/help.py"), "utf8");
    expect(Number(/^UNVERIFIED_NOTE_MAX = (\d+)$/m.exec(py)?.[1])).toBe(
      HELP_NOTE_MAX,
    );
    const spec = readFileSync(join(ROOT, "api/openapi.yaml"), "utf8");
    const limits = [
      ...spec.matchAll(
        /unverified_note:\n\s+type: \[string, "null"\]\n\s+minLength: (\d+)\n\s+maxLength: (\d+)/g,
      ),
    ];
    expect(limits).toHaveLength(3);
    for (const m of limits)
      expect([Number(m[1]), Number(m[2])]).toEqual([1, HELP_NOTE_MAX]);
  });

  test("пометка сервера проходит проверку клиента и показывается как есть", () => {
    expect(
      isHelpContactList({
        contacts: cfg.contacts,
        verified_by_operator: cfg.verified_by_operator,
        unverified_note: cfg.unverified_note,
      }),
    ).toBe(true);
    expect(helpNote(cfg.verified_by_operator, cfg.unverified_note)).toBe(
      cfg.unverified_note,
    );
  });
});

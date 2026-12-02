/**
 * Б-110 (АР-60): человек видит, что список служб помощи не проверен оператором, — на экране «Помощь», в кризисе чата
 * (событие и история), в кризисе черновика и у остановленного безопасностью сообщения. Пометка рядом со списком,
 * 112 и список на месте; при проверенном списке пометки нет. Тексты выдуманные.
 */
import { screen, waitFor, within } from "@testing-library/react";
import { CONTACTS, FakeServer, HELP, HELP_NOTE, HELP_VERIFIED, crisis, helpBody } from "../test/fakeApi";
import { heading, renderApp, type Rendered } from "../test/renderApp";

const note = (root: HTMLElement | Document = document) => root.querySelector<HTMLElement>("[data-help-note]");

/** Пометка идёт сразу после списка контактов (список и 112 не сдвигаются вниз) и нейтральна: «i», не ошибка. */
function expectNoteAfterList(root: HTMLElement) {
  const n = note(root);
  expect(n).not.toBeNull();
  expect(n).toHaveTextContent(HELP_NOTE);
  expect(n!.previousElementSibling).toHaveClass("contacts");
  expect(within(n!.previousElementSibling as HTMLElement).getByRole("link", { name: "112" })).toHaveAttribute("href", "tel:112");
  expect(n!.querySelector(".note--info")).not.toBeNull();
  expect(n!.querySelector(".note--error, [role=alert]")).toBeNull();
}

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  return server;
}

async function openHelp(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Твой личный агент");
  await r.user.click(screen.getByRole("button", { name: /Помощь/ }));
  await heading("Помощь");
  await waitFor(() => expect(screen.queryByText("Загружаем контакты…")).toBeNull());
  return r;
}

async function openChat(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.pressMain();
  await heading("Твой агент");
  await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
  return r;
}

async function say(r: Rendered, text: string) {
  const input = screen.getByRole("textbox", { name: "Сообщение агенту" });
  await r.user.type(input, text);
  await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
}

describe("«Помощь» — GET /help и пометка о проверке списка", () => {
  test("verified_by_operator = false — пометка под списком, 112 ссылкой; запрос только к /help", async () => {
    const r = await openHelp(new FakeServer());
    const section = document.querySelector("[data-screen=help]") as HTMLElement;
    expectNoteAfterList(section);
    expect(screen.queryByText(/Не получилось загрузить полный список/)).toBeNull();
    expect(r.server.calls("GET", "/help")).toHaveLength(1);
    expect(r.server.log.some((l) => l.path === "/help/contacts")).toBe(false);
  });

  test("проверенный список (verified = true, пометка null) — пометки нет, список на месте", async () => {
    const server = new FakeServer();
    server.help = HELP_VERIFIED;
    await openHelp(server);
    expect(screen.getByRole("link", { name: "112" })).toHaveAttribute("href", "tel:112");
    expect(note()).toBeNull();
    expect(screen.queryByText(HELP_NOTE)).toBeNull();
  });

  test("не проверен, но пометка null — пометки нет (текст пометки только серверный)", async () => {
    const server = new FakeServer();
    server.help = { ...HELP, unverified_note: null };
    await openHelp(server);
    expect(screen.getByRole("link", { name: "112" })).toBeInTheDocument();
    expect(note()).toBeNull();
  });

  test("свой список сервера — записи по порядку, 112 в конце, пометка под ними", async () => {
    const line = { name: "Линия помощи", phone: "8-800-000-00-00", description: "Выдуманная линия." };
    const server = new FakeServer().inject("GET", "/help", 200, helpBody([line]));
    await openHelp(server);
    const section = document.querySelector("[data-screen=help]") as HTMLElement;
    expect(within(section).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["tel:88000000000", "tel:112"]);
    expectNoteAfterList(section);
  });

  test.each([
    ["старый вид — массив", CONTACTS],
    ["нет unverified_note", { contacts: CONTACTS, verified_by_operator: false }],
    ["verified_by_operator строкой", { ...HELP, verified_by_operator: "false" }],
    ["проверенный с пометкой", { ...HELP_VERIFIED, unverified_note: HELP_NOTE }],
    ["лишнее поле", { ...HELP, note: "внутренняя пометка" }],
    ["пустой список", { ...HELP, contacts: [] }],
  ])("нарушение контракта (%s) — запасной 112 и пояснение, пометки сервера нет", async (_n, body) => {
    const server = new FakeServer().inject("GET", "/help", 200, body);
    await openHelp(server);
    expect(await screen.findByText(/Не получилось загрузить полный список/)).toBeInTheDocument();
    const section = document.querySelector("[data-screen=help]") as HTMLElement;
    expect(within(section).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["tel:112"]);
    expect(note()).toBeNull();
  });
});

describe("Кризис чата — пометка рядом с контактами", () => {
  test("событие crisis с verified = false — пометка под контактами, ответ протокола и порядок блоков прежние", async () => {
    const server = pairedServer();
    server.reply({ steps: [crisis("Ответ протокола.")] });
    const r = await openChat(server);
    await say(r, "Мне очень плохо");
    const block = await screen.findByRole("region", { name: "Контакты помощи" });
    expectNoteAfterList(block);
    // Порядок внутри блока: заголовок, контакты, пометка, «Все контакты помощи».
    const order = [...block.children].map((el) => (el.matches("[data-help-note]") ? "note" : el.className || el.tagName));
    expect(order).toEqual(["crisis__title", "contacts", "note", "btn btn--block btn--ghost"]);
    expect(screen.getByText("Ответ протокола.")).toBeInTheDocument();
    expect(server.calls("GET", "/help")).toHaveLength(0);
  });

  test("событие crisis с verified = true — пометки нет", async () => {
    const server = pairedServer();
    server.reply({ steps: [crisis("Ответ протокола.", { help: HELP_VERIFIED })] });
    const r = await openChat(server);
    await say(r, "Мне очень плохо");
    const block = await screen.findByRole("region", { name: "Контакты помощи" });
    expect(within(block).getByRole("link", { name: "112" })).toBeInTheDocument();
    expect(note(block)).toBeNull();
  });

  test("кризисный ответ из истории — контакты и пометка из GET /help", async () => {
    const server = pairedServer();
    server.addChat("agent", "Ответ протокола из истории.", undefined, { crisis: true });
    await openChat(server);
    const block = await screen.findByRole("region", { name: "Контакты помощи" });
    await waitFor(() => expect(note(block)).not.toBeNull());
    expectNoteAfterList(block);
    expect(server.calls("GET", "/help")).toHaveLength(1);
    expect(server.log.some((l) => l.path === "/help/contacts")).toBe(false);
  });

  test("история: GET /help не по контракту — 112 на месте, пометки нет", async () => {
    const server = pairedServer();
    server.addChat("agent", "Ответ протокола из истории.", undefined, { crisis: true });
    server.inject("GET", "/help", 200, CONTACTS);
    await openChat(server);
    const block = await screen.findByRole("region", { name: "Контакты помощи" });
    await waitFor(() => expect(server.calls("GET", "/help")).toHaveLength(1));
    expect(within(block).getByRole("link", { name: "112" })).toHaveAttribute("href", "tel:112");
    expect(note(block)).toBeNull();
  });
});

describe("Кризис черновика — пометка рядом с контактами", () => {
  const PROTOCOL = "Выдуманный ответ протокола: сейчас важнее всего твоя безопасность.";

  function draftServer(): FakeServer {
    const server = pairedServer();
    server.addChat("owner", "Мне обидно");
    server.addChat("agent", "Слышу тебя.");
    return server;
  }

  async function openCrisis(server: FakeServer): Promise<HTMLElement> {
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    return screen.findByRole("region", { name: "Контакты помощи" });
  }

  test("DraftCrisis с verified = false — пометка под контактами; текст протокола целиком, порядок блоков прежний", async () => {
    const block = await openCrisis(draftServer().draftReply({ kind: "crisis", text: PROTOCOL }));
    expectNoteAfterList(block);
    expect(within(block).getByText(PROTOCOL)).toBeInTheDocument();
    const order = [...block.children].map((el) => (el.matches("[data-help-note]") ? "note" : el.className || el.tagName));
    expect(order.slice(0, 4)).toEqual(["crisis__text", "crisis__title", "contacts", "note"]);
  });

  test("DraftCrisis проверенного списка — пометки нет", async () => {
    const server = draftServer();
    server.help = HELP_VERIFIED;
    const block = await openCrisis(server.draftReply({ kind: "crisis", text: PROTOCOL }));
    expect(within(block).getByRole("link", { name: "112" })).toBeInTheDocument();
    expect(note(block)).toBeNull();
  });

  test("DraftCrisis без признака (нарушение контракта) — протокол и 112 всё равно, пометки нет", async () => {
    const server = draftServer().draftReply({ kind: "crisis", text: PROTOCOL, extra: { verified_by_operator: undefined, unverified_note: undefined } });
    const block = await openCrisis(server);
    expect(within(block).getByText(PROTOCOL)).toBeInTheDocument();
    expect(within(block).getByRole("link", { name: "112" })).toHaveAttribute("href", "tel:112");
    expect(note(block)).toBeNull();
  });
});

describe("Остановленное безопасностью сообщение — пометка у контактов протокола", () => {
  async function openWithheld(server: FakeServer): Promise<HTMLElement> {
    const row = server.addFeed({ author: "me", original: "Остановленное", status: "withheld", withheld_reason: "safety", withheld_crisis: "violence" });
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    const li = await waitFor(() => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement);
    return within(li).getByRole("region", { name: "Контакты помощи" });
  }

  test("verified = false — пометка под контактами из GET /help", async () => {
    const server = pairedServer();
    const help = await openWithheld(server);
    await waitFor(() => expect(note(help)).not.toBeNull());
    expectNoteAfterList(help);
    expect(server.calls("GET", "/help")).toHaveLength(1);
  });

  test("verified = true — пометки нет", async () => {
    const server = pairedServer();
    server.help = HELP_VERIFIED;
    const help = await openWithheld(server);
    await waitFor(() => expect(server.calls("GET", "/help")).toHaveLength(1));
    expect(await within(help).findByRole("link", { name: "112" })).toBeInTheDocument();
    expect(note(help)).toBeNull();
  });
});

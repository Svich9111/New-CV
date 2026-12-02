/**
 * A4, ревью безопасности 5.3 / DECISIONS АР-61 — клиентская часть дневных лимитов черновиков и отправок и «черновика
 * без вердикта» (ТЗ §2 п.7, §9.3, §10) на заглушке по контракту (`DraftRateLimited`, `SendRateLimited`, пример
 * `no_verdict` у 503 `llm_unavailable`). Тексты выдуманные.
 *
 * - 429 у «Отправить» и «Отправить снова», 503 `llm_unavailable` у создания и «Другого варианта» — строка о помощи
 *   (112 и раздел «Помощь»): отказ случился до проверки безопасности, кризис не исключён.
 * - 429 на этих путях — дневной лимит до 00:00 UTC: свой текст и срок (`limitUntilText`), без «Повторить» и без
 *   «Проверить ленту» (ничего не отправлено); черновик и сообщение на месте.
 */
import { screen, waitFor, within } from "@testing-library/react";
import { errorText, isDailyLimit } from "../api/messages";
import { FakeServer, NO_VERDICT_BODY } from "../test/fakeApi";
import { fakeTelegram } from "../test/fakeTelegram";
import { heading, renderApp, type Rendered } from "../test/renderApp";

const TURN = "Мне обидно, что ужин опять отменился";
/** Срок из `Retry-After: 18000` по часам устройства: «после ЧЧ:ММ (через 5 ч)», возможно с «завтра». */
const UNTIL_5H = /(завтра )?после \d{2}:\d{2} \(через 5 ч\)\./;

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  server.addChat("owner", TURN);
  server.addChat("agent", "Слышу, как тебе обидно.");
  return server;
}

const sends = (r: Rendered) => r.server.log.filter((l) => l.method === "POST" && /^\/drafts\/[^/]+\/send$/.test(l.path));
const creates = (r: Rendered) => r.server.calls("POST", "/drafts");
const field = () => screen.getByLabelText("Текст сообщения партнёру") as HTMLTextAreaElement;
const draftScreen = () => document.querySelector("[data-screen=draft]") as HTMLElement;

async function toChat(server = pairedServer()): Promise<Rendered> {
  const r = renderApp({ server, tg: fakeTelegram() });
  await heading("Вы пара");
  await r.pressMain();
  await heading("Твой агент");
  return r;
}

async function openDraft(server = pairedServer()): Promise<Rendered> {
  const r = await toChat(server);
  await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
  await heading("Черновик");
  await screen.findByLabelText("Текст сообщения партнёру");
  return r;
}

function expectHelpLine(scope: HTMLElement) {
  expect(within(scope).getByRole("link", { name: "112" })).toHaveAttribute("href", "tel:112");
  expect(within(scope).getByRole("button", { name: "Все контакты помощи" })).toBeInTheDocument();
}

describe("Тексты дневных лимитов (errorText)", () => {
  test("со сроком — текст операции и «когда снова можно» через limitUntilText", () => {
    expect(errorText("rate_limited", "серверный", 18000, "draftSend")).toMatch(
      new RegExp(`^Лимит отправок на сегодня исчерпан — сообщение не отправлено, черновик сохранён\\. Отправить можно будет ${UNTIL_5H.source}$`),
    );
    expect(errorText("rate_limited", "серверный", 18000, "messageResend")).toMatch(
      /^Лимит отправок на сегодня исчерпан — сообщение не отправлено снова и осталось в ленте\. Отправить снова можно будет /,
    );
    expect(errorText("rate_limited", "серверный", 18000, "draftCreate")).toMatch(
      /^Лимит черновиков на сегодня исчерпан — разговор сохранён\. Агент снова подготовит черновик (завтра )?после /,
    );
    expect(errorText("rate_limited", "серверный", 18000, "draftRegenerate")).toMatch(
      /^Лимит черновиков на сегодня исчерпан — черновик сохранён\. Другой вариант агент напишет (завтра )?после /,
    );
  });

  test("без Retry-After — только текст операции, без «через»", () => {
    expect(errorText("rate_limited", "x", undefined, "draftSend")).toBe(
      "Лимит отправок на сегодня исчерпан — сообщение не отправлено, черновик сохранён.",
    );
    expect(errorText("rate_limited", "x", undefined, "draftRegenerate")).toBe("Лимит черновиков на сегодня исчерпан — черновик сохранён.");
  });

  test("другие пути — прежний общий текст с «через N»", () => {
    expect(errorText("rate_limited", "x", 30, "createCouple")).toBe("Слишком много запросов подряд. Подожди немного и попробуй снова — через 30 с.");
    expect(isDailyLimit("rate_limited", "createCouple")).toBe(false);
    expect(isDailyLimit("rate_limited", "draftSend")).toBe(true);
    expect(isDailyLimit("internal", "draftSend")).toBe(false);
  });
});

describe("Черновик: дневной лимит черновиков (429 DraftRateLimited)", () => {
  test("создание — текст лимита со сроком, без «Повторить»; разговор цел, ничего не отправлено", async () => {
    const r = await toChat(pairedServer().dailyLimits(0, null));
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Лимит черновиков на сегодня исчерпан — разговор сохранён.");
    expect(alert.textContent).toMatch(new RegExp(`Агент снова подготовит черновик ${UNTIL_5H.source}`));
    expect(screen.queryByRole("button", { name: "Повторить" })).toBeNull();
    expect(r.tg!.main.visible).toBe(false);
    expect(creates(r)).toHaveLength(1);
    await r.user.click(screen.getByRole("button", { name: "Вернуться в чат" }));
    await heading("Твой агент");
    expect(screen.getByText(TURN)).toBeInTheDocument();
    expect(sends(r)).toHaveLength(0);
  });

  test("«Другой вариант» — текст лимита, прежний текст и правка на месте, «Проверить ленту» нет", async () => {
    const server = pairedServer();
    const r = await openDraft(server);
    await r.user.type(field(), " моё");
    const before = field().value;
    server.dailyLimits(0, null);
    await r.user.click(screen.getByRole("button", { name: "Другой вариант" }));
    await r.user.click(screen.getByRole("button", { name: "Заменить" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Лимит черновиков на сегодня исчерпан — черновик сохранён.");
    expect(alert.textContent).toMatch(new RegExp(`Другой вариант агент напишет ${UNTIL_5H.source}`));
    expect(field().value).toBe(before);
    expect(screen.queryByRole("button", { name: "Проверить ленту сообщений пары" })).toBeNull();
    expect([...server.draftRows.values()][0]).toMatchObject({ status: "draft", version: 1 });
    expect(sends(r)).toHaveLength(0);
  });

  test("кризис при исчерпанном лимите не останавливается — протокол и помощь", async () => {
    const r = await toChat(pairedServer().dailyLimits(0, null).draftReply({ kind: "crisis" }));
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    const region = await screen.findByRole("region", { name: "Контакты помощи" });
    expect(within(region).getByRole("link", { name: "112" })).toBeInTheDocument();
    expect(screen.queryByText(/Лимит черновиков/)).toBeNull();
  });
});

describe("Черновик: 503 llm_unavailable (в том числе без вердикта классификатора) — помощь всегда", () => {
  test("создание, пример no_verdict — свой текст, строка о помощи, «Повторить» есть", async () => {
    const r = await toChat(pairedServer().draftReply({ kind: "status", status: 503, body: NO_VERDICT_BODY }));
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Разговор сохранён");
    expectHelpLine(draftScreen());
    expect(screen.getByRole("button", { name: "Повторить" })).toBeInTheDocument();
    await r.user.click(screen.getByRole("button", { name: "Все контакты помощи" }));
    await heading("Помощь");
    expect(sends(r)).toHaveLength(0);
  });

  test("создание, llm_unavailable без указания на помощь в message — строка о помощи всё равно", async () => {
    const r = await toChat(pairedServer().draftReply({ kind: "status", status: 503, body: { code: "llm_unavailable", message: "x" } }));
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    await screen.findByRole("alert");
    expectHelpLine(draftScreen());
  });

  test("«Другой вариант» — строка о помощи, прежний текст на месте", async () => {
    const r = await openDraft();
    const before = field().value;
    r.server.draftReply({ kind: "status", status: 503, body: NO_VERDICT_BODY });
    await r.user.click(screen.getByRole("button", { name: "Другой вариант" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Прежний текст на месте");
    expectHelpLine(draftScreen());
    expect(field().value).toBe(before);
    expect(sends(r)).toHaveLength(0);
  });

  test("503 без вердикта не засчитывается в лимит черновиков (заглушка по контракту)", async () => {
    const server = pairedServer().dailyLimits(1, null).draftReply({ kind: "status", status: 503, body: NO_VERDICT_BODY });
    const r = await toChat(server);
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    await screen.findByRole("alert");
    await r.user.click(screen.getByRole("button", { name: "Повторить" }));
    await screen.findByLabelText("Текст сообщения партнёру");
    expect(server.draftsLeft).toBe(0);
  });

  test("прочие 503 на «Отправить» помощь не добавляют (только свои коды операции)", async () => {
    const r = await openDraft();
    const id = [...r.server.draftRows.keys()][0];
    r.server.inject("POST", `/drafts/${id}/send`, 500, { code: "internal", message: "x" });
    await r.pressMain();
    await screen.findByRole("alert");
    expect(within(draftScreen()).queryByRole("link", { name: "112" })).toBeNull();
    expect(screen.getByRole("button", { name: "Проверить ленту сообщений пары" })).toBeInTheDocument();
  });
});

describe("«Отправить»: дневной лимит отправок (429 SendRateLimited)", () => {
  test("текст лимита со сроком, строка о помощи, без «Проверить ленту»; черновик с правкой цел и уходит позже", async () => {
    const server = pairedServer();
    const r = await openDraft(server);
    const id = [...server.draftRows.keys()][0];
    await r.user.type(field(), " Правка.");
    const edited = field().value;
    server.dailyLimits(null, 0);
    await r.pressMain();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Лимит отправок на сегодня исчерпан — сообщение не отправлено, черновик сохранён.");
    expect(alert.textContent).toMatch(new RegExp(`Отправить можно будет ${UNTIL_5H.source}`));
    expectHelpLine(draftScreen());
    expect(screen.queryByRole("button", { name: "Проверить ленту сообщений пары" })).toBeNull();
    expect(r.tg!.haptics).toContain("notify:error");
    // Ничего не отправлено: правка сохранена на сервере (PATCH), черновик остался `draft`, лента пуста.
    expect(field().value).toBe(edited);
    expect(server.draftRows.get(id)).toMatchObject({ status: "draft", version: 2, text: edited });
    expect(server.feed).toHaveLength(0);
    expect(r.tg!.main).toMatchObject({ visible: true, active: true });
    // Окно закончилось — тот же черновик уходит нажатием «Отправить» с актуальной версией.
    server.dailyLimits(null, null);
    await r.pressMain();
    await heading("Сообщения пары");
    expect(sends(r).map((l) => l.body)).toEqual([{ expected_version: 2 }, { expected_version: 2 }]);
    expect(server.draftRows.get(id)?.status).toBe("sent");
  });

  test("без Retry-After — текст лимита без срока, помощь на месте", async () => {
    const server = pairedServer();
    const r = await openDraft(server);
    server.dailyLimits(null, 0, null);
    await r.pressMain();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/Лимит отправок на сегодня исчерпан — сообщение не отправлено, черновик сохранён\.$/);
    expect(alert.textContent).not.toMatch(/через|после/);
    expectHelpLine(draftScreen());
  });

  test("«Все контакты помощи» под лимитом ведёт в «Помощь», назад — черновик на месте", async () => {
    const server = pairedServer();
    const r = await openDraft(server);
    const text = field().value;
    server.dailyLimits(null, 0);
    await r.pressMain();
    await screen.findByRole("alert");
    await r.user.click(screen.getByRole("button", { name: "Все контакты помощи" }));
    await heading("Помощь");
    await r.pressBack();
    await heading("Черновик");
    expect((await screen.findByLabelText("Текст сообщения партнёру") as HTMLTextAreaElement).value).toBe(text);
    expect(sends(r)).toHaveLength(1);
  });
});

describe("«Отправить снова»: дневной лимит отправок, общий с «Отправить»", () => {
  async function openFeed(server: FakeServer): Promise<Rendered> {
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    await waitFor(() => expect(screen.queryByText("Загружаем сообщения…")).toBeNull());
    return r;
  }
  const item = (id: string) => document.querySelector(`[data-id="${id}"]`) as HTMLElement;

  test("429 — текст лимита со сроком, строка о помощи, кнопки «Отправить снова» нет; сообщение как было", async () => {
    const server = pairedServer();
    const row = server.addFeed({ author: "me", original: "Мой одобренный текст", status: "withheld", withheld_reason: "pipeline_error" });
    server.dailyLimits(null, 0);
    const r = await openFeed(server);
    await r.user.click(within(item(row.id)).getByRole("button", { name: "Отправить снова" }));
    const alert = await within(item(row.id)).findByRole("alert");
    expect(alert).toHaveTextContent("Лимит отправок на сегодня исчерпан — сообщение не отправлено снова и осталось в ленте.");
    expect(alert.textContent).toMatch(new RegExp(`Отправить снова можно будет ${UNTIL_5H.source}`));
    expectHelpLine(item(row.id));
    expect(within(item(row.id)).queryByRole("button", { name: /Отправить снова|Попробовать снова/ })).toBeNull();
    expect(item(row.id)).toHaveAttribute("data-status", "withheld");
    expect(within(item(row.id)).getByText("Мой одобренный текст")).toBeInTheDocument();
    expect(server.resent.get(row.id)).toBeUndefined();
    await r.user.click(within(item(row.id)).getByRole("button", { name: "Все контакты помощи" }));
    await heading("Помощь");
  });

  test("общий счётчик: «Отправить снова» израсходовало последнюю отправку — «Отправить» черновика получает 429", async () => {
    const server = pairedServer();
    const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "attempts_exhausted" });
    server.dailyLimits(null, 1);
    const r = await openFeed(server);
    await r.user.click(within(item(row.id)).getByRole("button", { name: "Отправить снова" }));
    await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
    expect(server.sendsLeft).toBe(0);
    await r.pressBack();
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    await screen.findByLabelText("Текст сообщения партнёру");
    await r.pressMain();
    expect(await screen.findByRole("alert")).toHaveTextContent("Лимит отправок на сегодня исчерпан");
    expect(sends(r)).toHaveLength(1);
    expect([...server.draftRows.values()][0].status).toBe("draft");
  });
});

describe("помощь при дневном лимите черновиков (A0: принцип 7, осторожнее)", () => {
  it("needsHelp: 429 у создания и «Другого варианта» тоже ведёт к помощи", async () => {
    const { needsHelp } = await import("./Draft");
    expect(needsHelp("rate_limited", "draftCreate")).toBe(true);
    expect(needsHelp("rate_limited", "draftRegenerate")).toBe(true);
    expect(needsHelp("rate_limited", "draftSend")).toBe(true);
  });
});

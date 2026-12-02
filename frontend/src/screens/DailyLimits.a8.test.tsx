/**
 * A8, повторная проверка (раунд 2) клиентской части АР-61 (ТЗ §2 п.7, §9.3, §10): что не покрыто
 * `DailyLimits.ar61.test.tsx` — строка «Помощь» в интерфейсе при 429 создания и «Другого варианта», произвольный
 * `message` сервера, `Retry-After` мусорный/нулевой/огромный, «Отправить снова»: прочие ошибки — без помощи, после
 * нового открытия ленты кнопка возвращается; лимит черновиков не мешает «Отправить». Тексты выдуманные.
 */
import { screen, waitFor, within } from "@testing-library/react";
import { errorText, limitUntilText } from "../api/messages";
import { FakeServer } from "../test/fakeApi";
import { fakeTelegram } from "../test/fakeTelegram";
import { heading, renderApp, type Rendered } from "../test/renderApp";

const TURN = "Мне обидно, что поход в кино опять перенёсся";
const SERVER_SECRET = "СЕРВЕРНЫЙ-ТЕКСТ-A8";

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  server.addChat("owner", TURN);
  server.addChat("agent", "Слышу тебя.");
  return server;
}

const field = () => screen.getByLabelText("Текст сообщения партнёру") as HTMLTextAreaElement;
const draftScreen = () => document.querySelector("[data-screen=draft]") as HTMLElement;
const sends = (r: Rendered) => r.server.log.filter((l) => l.method === "POST" && /^\/drafts\/[^/]+\/send$/.test(l.path));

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

describe("A8 р2: строка «Помощь» при 429 черновиков — в интерфейсе, не только в needsHelp", () => {
  test("создание: 429 — строка о помощи под ошибкой, переход в «Помощь»", async () => {
    const r = await toChat(pairedServer().dailyLimits(0, null));
    await r.user.click(await screen.findByRole("button", { name: "Подготовить сообщение" }));
    await screen.findByRole("alert");
    expectHelpLine(draftScreen());
    await r.user.click(within(draftScreen()).getByRole("button", { name: "Все контакты помощи" }));
    await heading("Помощь");
  });

  test("«Другой вариант»: 429 — строка о помощи; лимит черновиков не мешает «Отправить»", async () => {
    const server = pairedServer();
    const r = await openDraft(server);
    const text = field().value;
    server.dailyLimits(0, null);
    await r.user.click(screen.getByRole("button", { name: "Другой вариант" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Лимит черновиков на сегодня исчерпан");
    expectHelpLine(draftScreen());
    expect(field().value).toBe(text);
    await r.pressMain();
    await heading("Сообщения пары");
    expect(sends(r)).toHaveLength(1);
  });
});

describe("A8 р2: текст сервера и Retry-After", () => {
  test("429 с произвольным message сервера — текст лимита и строка о помощи на месте", async () => {
    const r = await openDraft();
    const id = [...r.server.draftRows.keys()][0];
    r.server.inject("POST", `/drafts/${id}/send`, 429, { code: "rate_limited", message: SERVER_SECRET }, { "Retry-After": "3600" });
    await r.pressMain();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Лимит отправок на сегодня исчерпан");
    expectHelpLine(draftScreen());
  });

  test.each(["abc", "-5", "0", "1.5", " ", "99999999999999"])("Retry-After «%s» — без NaN/Invalid/«через 0», помощь на месте", async (value) => {
    const r = await openDraft();
    const id = [...r.server.draftRows.keys()][0];
    r.server.inject("POST", `/drafts/${id}/send`, 429, { code: "rate_limited", message: "x" }, { "Retry-After": value });
    await r.pressMain();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/(^|: )Лимит отправок на сегодня исчерпан — сообщение не отправлено, черновик сохранён\./);
    expect(alert.textContent).not.toMatch(/NaN|Invalid|undefined|через 0|через -/);
    expectHelpLine(draftScreen());
    expect(screen.queryByRole("button", { name: "Проверить ленту сообщений пары" })).toBeNull();
  });

  test("errorText и limitUntilText на краях: NaN, бесконечность, отрицательное, 1 с", () => {
    for (const v of [Number.NaN, Number.POSITIVE_INFINITY, -1, 0]) {
      const t = errorText("rate_limited", "x", v, "draftSend");
      expect(t).not.toMatch(/NaN|Invalid|Infinity|через 0|через -/);
      expect(t.startsWith("Лимит отправок на сегодня исчерпан")).toBe(true);
    }
    expect(limitUntilText(Number.NaN)).toBe("позже");
    expect(limitUntilText(-1)).toBe("позже");
    expect(limitUntilText(1, Date.UTC(2026, 11, 2, 23, 59, 59))).toMatch(/после \d{2}:\d{2} \(через 1 с\)$/);
  });
});

describe("A8 р2: «Отправить снова»", () => {
  async function openFeed(server: FakeServer): Promise<Rendered> {
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    await waitFor(() => expect(screen.queryByText("Загружаем сообщения…")).toBeNull());
    return r;
  }
  const item = (id: string) => document.querySelector(`[data-id="${id}"]`) as HTMLElement;

  test("500 — подпись без строки о помощи, кнопка остаётся (помощь — только у лимита)", async () => {
    const server = pairedServer();
    const row = server.addFeed({ author: "me", original: "Одобренный текст", status: "withheld", withheld_reason: "pipeline_error" });
    server.inject("POST", `/couple/messages/${row.id}/resend`, 500, { code: "internal", message: "x" });
    const r = await openFeed(server);
    await r.user.click(within(item(row.id)).getByRole("button", { name: "Отправить снова" }));
    await within(item(row.id)).findByRole("alert");
    expect(within(item(row.id)).queryByRole("link", { name: "112" })).toBeNull();
    expect(within(item(row.id)).getByRole("button", { name: /Отправить снова|Попробовать снова/ })).toBeInTheDocument();
  });

  test("429, затем новое открытие ленты в новом окне — кнопка снова есть и отправляет", async () => {
    const server = pairedServer();
    const row = server.addFeed({ author: "me", original: "Одобренный текст", status: "withheld", withheld_reason: "pipeline_error" });
    server.dailyLimits(null, 0);
    const r = await openFeed(server);
    await r.user.click(within(item(row.id)).getByRole("button", { name: "Отправить снова" }));
    await within(item(row.id)).findByRole("alert");
    expect(within(item(row.id)).queryByRole("button", { name: "Отправить снова" })).toBeNull();
    server.dailyLimits(null, null);
    await r.pressBack();
    await heading("Вы пара");
    await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
    await heading("Сообщения пары");
    const again = await within(item(row.id)).findByRole("button", { name: "Отправить снова" });
    expect(within(item(row.id)).queryByRole("link", { name: "112" })).toBeNull();
    await r.user.click(again);
    await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
  });
});

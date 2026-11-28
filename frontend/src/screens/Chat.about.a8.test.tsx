/**
 * A8, связка 0022, раунд 1 — клиент 3.4 (раунд 4, АР-58): «Ответить с агентом» с `about_message_id`, восстановление
 * режима после перезапуска, «Отправить снова», возврат к черновику. Независимые проверки к критериям карточки 3.4
 * («Заметки A4 (раунд 4)») и ТЗ §2 п.2, §4.4 п.5, §10. Заглушка — по контракту (`src/test/fakeApi.ts`). Тексты
 * выдуманные.
 */
import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import { FakeServer, type FeedRow } from "../test/fakeApi";
import { heading, renderApp, type Rendered } from "../test/renderApp";

afterEach(cleanup);

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  return server;
}

const input = () => screen.getByRole("textbox", { name: "Сообщение агенту" });
const posts = (s: FakeServer) => s.calls("POST", "/chat/messages").map((l) => l.body as Record<string, unknown>);
const flush = () => act(async () => new Promise((res) => setTimeout(res, 20)));
const replyNote = () => document.querySelector("[data-reply-to]");
const partnerSends = (s: FakeServer) => s.log.filter((l) => l.method === "POST" && (l.path.endsWith("/send") || l.path.endsWith("/resend")));

async function say(r: Rendered, text: string) {
  await r.user.type(input(), text);
  await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Отправить агенту" })).toBeInTheDocument());
}

async function toFeed(r: Rendered) {
  await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
  await heading("Сообщения пары");
  await waitFor(() => expect(screen.queryByText("Загружаем сообщения…")).toBeNull());
}

async function replyTo(r: Rendered, row: FeedRow) {
  const li = await waitFor(() => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement);
  await r.user.click(within(li).getByRole("button", { name: "Ответить с агентом" }));
  await heading("Твой агент");
  await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
}

/** Задержать ответ на `n`-й (с 1) подходящий запрос — сервер его уже обработал, — пока тест не отпустит. */
function holdNth(server: FakeServer, method: string, re: RegExp, n: number) {
  const orig = server.fetch;
  let release!: () => void;
  const open = new Promise<void>((r) => (release = r));
  let seen = 0;
  let held = false;
  server.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const res = await orig(input, init);
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, "http://app.test");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    if ((init.method ?? "GET").toUpperCase() === method && re.test(path) && ++seen === n) {
      held = true;
      await open;
    }
    return res;
  };
  return { release: () => release(), held: () => held };
}

/** История «после перезапуска»: последняя своя реплика — о входящем `m1`. */
function restartedAbout(): { server: FakeServer; m1: FeedRow } {
  const server = pairedServer();
  const m1 = server.addFeed({ author: "partner", original: "Входящее про выходные", status: "read" });
  server.addChat("owner", "Что он имел в виду?", undefined, {
    client_message_id: "11111111-1111-4111-8111-111111111111",
    about_message_id: m1.id,
  });
  server.addChat("agent", "Давай разберёмся.", undefined, { reply_to: server.chat[0].id });
  return { server, m1 };
}

describe("ТЗ §4.4 п.5, карточка 3.4 р.4: about_message_id — ровно у нужного входящего", () => {
  test("422 validation_error под ключом: «Отправить ещё раз» — новый ключ, но тот же входящий (режим не теряется)", async () => {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Первое", status: "read" });
    server.addFeed({ author: "partner", original: "Второе", status: "read" });
    const r = renderApp({ server });
    await heading("Вы пара");
    await toFeed(r);
    await replyTo(r, m1);
    server.inject("POST", "/chat/messages", 422, { code: "validation_error", message: "Проверьте данные" });
    await r.user.type(input(), "Про первое");
    await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
    const alert = await screen.findByRole("alert");
    await r.user.click(within(alert).getByRole("button", { name: "Отправить ещё раз" }));
    await waitFor(() => expect(server.chat.filter((m) => m.author === "owner")).toHaveLength(1));
    const [first, second] = posts(server);
    expect(first.about_message_id).toBe(m1.id);
    expect(second.about_message_id).toBe(m1.id);
    expect(second.client_message_id).not.toBe(first.client_message_id);
    expect(server.chat.find((m) => m.author === "owner")!.about_message_id).toBe(m1.id);
  });

  test("после восстановления режима реплика несёт id восстановленного входящего, а не другого из ленты", async () => {
    const { server, m1 } = restartedAbout();
    const newer = server.addFeed({ author: "partner", original: "Новое входящее", status: "delivered" });
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await waitFor(() => expect(replyNote()).toHaveAttribute("data-reply-to", m1.id));
    await say(r, "Продолжаю");
    expect(posts(server).map((b) => b.about_message_id)).toEqual([m1.id]);
    expect(posts(server)[0].about_message_id).not.toBe(newer.id);
    // Восстановление само ничего не отправляет: ни реплики, ни черновика, ни партнёру.
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
    expect(partnerSends(server)).toHaveLength(0);
  });

  test("восстановление без единого нажатия не шлёт ни реплики агенту, ни черновика, ни сообщения партнёру", async () => {
    const { server, m1 } = restartedAbout();
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await waitFor(() => expect(replyNote()).toHaveAttribute("data-reply-to", m1.id));
    await flush();
    expect(server.calls("POST", "/chat/messages")).toHaveLength(0);
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
    expect(partnerSends(server)).toHaveLength(0);
  });

  // A8-0022-2: правило карточки — режим «по последней своей сохранённой реплике». Если человек успел отправить
  // обычную реплику, пока восстановление ждёт ленту, последняя реплика — уже без входящего, а режим всё равно
  // включается, и следующая реплика уходит с `about_message_id`, которого человек не выбирал.
  test.fails("A8-0022-2: обычная реплика, отправленная пока восстановление ждёт ленту, — режим не включается", async () => {
    const { server } = restartedAbout();
    // 1-й GET /couple/messages — главный экран (непрочитанные), 2-й — восстановление режима в чате.
    const hold = holdNth(server, "GET", /^\/couple\/messages$/, 2);
    const r = renderApp({ server });
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
    await waitFor(() => expect(hold.held()).toBe(true));
    expect(replyNote()).toBeNull();
    await say(r, "Это уже о другом");
    await waitFor(() => expect(server.chat.filter((m) => m.author === "owner")).toHaveLength(2));
    hold.release();
    await flush();
    expect(replyNote()).toBeNull();
    await say(r, "И ещё о другом");
    expect(posts(server).map((b) => b.about_message_id)).toEqual([undefined, undefined]);
  });
});

describe("Б-86: «Отправить снова» — один запрос и только по нажатию (ТЗ §2 п.2)", () => {
  test("открытие ленты, «Ответить с агентом» и возврат в ленту — ни одного resend", async () => {
    const server = pairedServer();
    const mine = server.addFeed({ author: "me", original: "Мой текст", status: "withheld", withheld_reason: "pipeline_error" });
    const inc = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
    const r = renderApp({ server });
    await heading("Вы пара");
    await toFeed(r);
    const li = await waitFor(() => document.querySelector(`[data-id="${mine.id}"]`) as HTMLElement);
    expect(within(li).getByRole("button", { name: "Отправить снова" })).toBeEnabled();
    await replyTo(r, inc);
    await r.pressBack();
    await heading("Сообщения пары");
    await flush();
    expect(server.log.filter((l) => l.path.endsWith("/resend"))).toHaveLength(0);
    expect(server.feed.find((f) => f.id === mine.id)!.status).toBe("withheld");
  });

  test("одно нажатие — ровно один запрос; после 202 кнопки нет, второго запроса не сделать", async () => {
    const server = pairedServer();
    const mine = server.addFeed({ author: "me", original: "Мой текст", status: "withheld", withheld_reason: "attempts_exhausted" });
    const r = renderApp({ server });
    await heading("Вы пара");
    await toFeed(r);
    const li = () => document.querySelector(`[data-id="${mine.id}"]`) as HTMLElement;
    await r.user.click(within(li()).getByRole("button", { name: "Отправить снова" }));
    await waitFor(() => expect(within(li()).queryByRole("button", { name: /Отправить снова|Отправляем снова/ })).toBeNull());
    await flush();
    expect(server.calls("POST", `/couple/messages/${mine.id}/resend`)).toHaveLength(1);
    expect(server.resent.get(mine.id)).toBe(1);
    expect(within(li()).getByText("Мой текст")).toBeInTheDocument();
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
  });
});

describe("Возврат к черновику (АР-58 п.3): ничего не уходит без «Отправить»", () => {
  test("найденный незавершённый ответ показан; ни PATCH, ни send, ни reject без нажатий", async () => {
    const server = pairedServer();
    server.addChat("owner", "Мне обидно");
    server.addChat("agent", "Слышу.");
    const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
    const d = server.addDraft({ text: "Начатый ответ", reply_to_id: m1.id, version: 2 });
    const r = renderApp({ server });
    await heading("Вы пара");
    await toFeed(r);
    await replyTo(r, m1);
    await r.user.click(screen.getByRole("button", { name: "Подготовить ответ" }));
    await heading("Ответ партнёру");
    const field = (await screen.findByLabelText("Текст сообщения партнёру")) as HTMLTextAreaElement;
    expect(field.value).toBe("Начатый ответ");
    await flush();
    const writes = server.log.filter((l) => l.path.startsWith(`/drafts/${d.id}`) && l.method !== "GET");
    expect(writes).toHaveLength(0);
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
    expect(partnerSends(server)).toHaveLength(0);
    expect(server.draftRows.get(d.id)!.status).toBe("draft");
  });
});

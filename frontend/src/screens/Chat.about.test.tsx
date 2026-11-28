/**
 * A4, задача 3.4, раунд 4 — «Ответить с агентом» в чате (Б-8, Б-30, АР-58 п.1; ТЗ §4.4 п.5) на заглушке по контракту
 * `POST /chat/messages {about_message_id}`: id входящего у каждой реплики в режиме ответа, сброс для другого входящего
 * и при выходе из режима, повтор по ключу с тем же id, 422 `bad_reply_target`, восстановление режима после
 * перезапуска. Тексты выдуманные.
 */
import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import { FakeServer, type FeedRow } from "../test/fakeApi";
import { heading, renderApp, type Rendered } from "../test/renderApp";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  return server;
}

afterEach(cleanup);

const input = () => screen.getByRole("textbox", { name: "Сообщение агенту" });
const posts = (r: Rendered) => r.server.calls("POST", "/chat/messages");
const flush = () => act(async () => new Promise((res) => setTimeout(res, 20)));
const replyNote = () => document.querySelector("[data-reply-to]");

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

/** В ленте — «Ответить с агентом» на `row`, затем чат. */
async function replyTo(r: Rendered, row: FeedRow) {
  const li = await waitFor(() => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement);
  await r.user.click(within(li).getByRole("button", { name: "Ответить с агентом" }));
  await heading("Твой агент");
  await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
}

async function start(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  return r;
}

async function openChat(server: FakeServer): Promise<Rendered> {
  const r = await start(server);
  await r.pressMain();
  await heading("Твой агент");
  await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
  return r;
}

describe("Б-30: id входящего у каждой реплики режима ответа", () => {
  test("ответ на первое — его id у каждой реплики; на второе — id второго; «Не отвечать на него» — без id", async () => {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Первое входящее", status: "read" });
    const m2 = server.addFeed({ author: "partner", original: "Второе входящее", status: "delivered" });
    const r = await start(server);
    await toFeed(r);
    await replyTo(r, m1);
    await say(r, "Про первое, раз");
    await say(r, "Про первое, два");
    await r.pressBack();
    await heading("Сообщения пары");
    await replyTo(r, m2);
    expect(replyNote()).toHaveAttribute("data-reply-to", m2.id);
    await say(r, "Про второе");
    await r.user.click(screen.getByRole("button", { name: "Не отвечать на него" }));
    await say(r, "Обычная реплика");
    const bodies = posts(r).map((l) => l.body as Record<string, unknown>);
    expect(bodies.map((b) => b.about_message_id)).toEqual([m1.id, m1.id, m2.id, undefined]);
    // Каждая реплика — со своим ключом; поле `about_message_id` вне режима в тело не попадает.
    expect(new Set(bodies.map((b) => b.client_message_id)).size).toBe(4);
    expect(Object.keys(bodies[3]).sort()).toEqual(["client_message_id", "text"]);
    // На сервере реплики хранят входящее.
    expect(server.chat.filter((m) => m.author === "owner").map((m) => m.about_message_id)).toEqual([m1.id, m1.id, m2.id, null]);
    // Реплики без режима ответа — без id и у пузыря.
    const own = [...document.querySelectorAll('li[data-author="owner"]')].map((li) => li.getAttribute("data-about"));
    expect(own).toEqual([m1.id, m1.id, m2.id, null]);
  });

  test("без пары режима нет — реплика без id", async () => {
    const server = new FakeServer().onboarded().pendingCouple();
    const r = renderApp({ server });
    await screen.findByText(/Приглашение уже создано/);
    await r.user.click(screen.getByRole("button", { name: "Поговорить с агентом" }));
    await heading("Твой агент");
    await waitFor(() => expect(screen.queryByText("Загружаем переписку…")).toBeNull());
    await say(r, "Привет");
    expect((posts(r)[0].body as Record<string, unknown>).about_message_id).toBeUndefined();
  });

  test("повтор по ключу — с тем же about_message_id, даже если режим ответа уже снят", async () => {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
    const r = await start(server);
    await toFeed(r);
    await replyTo(r, m1);
    // Сервер не получил реплику (обрыв до него), а история при сверке — тоже (нет связи): «неизвестно».
    server.failNetwork("POST", "/chat/messages");
    server.failNetwork("GET", "/chat/messages");
    await r.user.type(input(), "Про входящее");
    await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
    const retry = await screen.findByRole("button", { name: "Проверить и повторить" });
    await r.user.click(screen.getByRole("button", { name: "Не отвечать на него" }));
    expect(replyNote()).toBeNull();
    await r.user.click(retry);
    await waitFor(() => expect(server.chat.filter((m) => m.author === "owner")).toHaveLength(1));
    const [first, second] = posts(r).map((l) => l.body as Record<string, unknown>);
    expect(second.client_message_id).toBe(first.client_message_id);
    expect(second.about_message_id).toBe(m1.id);
    expect(server.chat.find((m) => m.author === "owner")!.about_message_id).toBe(m1.id);
  });
});

describe("422 bad_reply_target — реплика не потеряна, режим ответа снят", () => {
  test("подпись, текст в пузыре, режим снят; «Отправить ещё раз» — как обычная, с новым ключом", async () => {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
    const r = await start(server);
    await toFeed(r);
    await replyTo(r, m1);
    // Пока чат открыт, входящее стало недоступно (пара распалась и собрана заново — в ленте его нет).
    server.feed = server.feed.filter((f) => f.id !== m1.id);
    await r.user.type(input(), "Мой важный текст");
    await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("больше недоступно — режим ответа снят");
    expect(screen.getByText("Мой важный текст")).toBeInTheDocument();
    expect(replyNote()).toBeNull();
    expect(screen.getByRole("button", { name: "Подготовить сообщение" })).toBeInTheDocument();
    expect(server.chat).toHaveLength(0);
    await r.user.click(within(alert).getByRole("button", { name: "Отправить ещё раз" }));
    await waitFor(() => expect(server.chat.filter((m) => m.author === "owner")).toHaveLength(1));
    const [first, second] = posts(r).map((l) => l.body as Record<string, unknown>);
    expect(first.about_message_id).toBe(m1.id);
    expect(second.about_message_id).toBeUndefined();
    expect(second.client_message_id).toMatch(UUID);
    expect(second.client_message_id).not.toBe(first.client_message_id);
    expect(second.text).toBe("Мой важный текст");
    expect(server.chat.find((m) => m.author === "owner")!.about_message_id).toBeNull();
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
  });

  test("режим уже переключён на другое входящее — 422 по прежнему его не снимает", async () => {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Первое", status: "read" });
    const m2 = server.addFeed({ author: "partner", original: "Второе", status: "read" });
    const r = await start(server);
    await toFeed(r);
    await replyTo(r, m1);
    // Первая попытка — обрыв, история недоступна: реплика ждёт «Проверить и повторить» с входящим m1.
    server.failNetwork("POST", "/chat/messages");
    server.failNetwork("GET", "/chat/messages");
    await r.user.type(input(), "Про первое");
    await r.user.click(screen.getByRole("button", { name: "Отправить агенту" }));
    const retry = await screen.findByRole("button", { name: "Проверить и повторить" });
    await r.pressBack();
    await heading("Сообщения пары");
    await replyTo(r, m2);
    server.feed = server.feed.filter((f) => f.id !== m1.id);
    await r.user.click(retry.isConnected ? retry : screen.getByRole("button", { name: "Проверить и повторить" }));
    await screen.findByText(/больше недоступно — режим ответа снят/);
    expect(replyNote()).toHaveAttribute("data-reply-to", m2.id);
  });
});

describe("после перезапуска — режим ответа по последней своей реплике", () => {
  function withHistory(lastAbout: (m1: FeedRow) => string | null, earlierAbout: (m1: FeedRow) => string | null = () => null) {
    const server = pairedServer();
    const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
    server.addChat("owner", "Раньше", undefined, { client_message_id: "11111111-1111-4111-8111-111111111111", about_message_id: earlierAbout(m1) });
    server.addChat("agent", "Ответ", undefined, { reply_to: server.chat[0].id });
    server.addChat("owner", "Последняя", undefined, { client_message_id: "22222222-2222-4222-8222-222222222222", about_message_id: lastAbout(m1) });
    server.addChat("agent", "Ответ 2", undefined, { reply_to: server.chat[2].id });
    return { server, m1 };
  }

  test("последняя реплика о входящем — режим восстановлен, следующая реплика и «Подготовить ответ» — с ним", async () => {
    const { server, m1 } = withHistory((m) => m.id);
    const r = await openChat(server);
    await waitFor(() => expect(replyNote()).toHaveAttribute("data-reply-to", m1.id));
    expect(replyNote()).toHaveTextContent("Ответ на сообщение партнёра от");
    await say(r, "Продолжаю про входящее");
    expect((posts(r)[0].body as Record<string, unknown>).about_message_id).toBe(m1.id);
    await r.user.click(screen.getByRole("button", { name: "Подготовить ответ" }));
    await heading("Ответ партнёру");
    await screen.findByLabelText("Текст сообщения партнёру");
    expect(server.calls("POST", "/drafts")[0].body).toEqual({ reply_to_id: m1.id });
    expect(server.log.filter((l) => l.path.endsWith("/send"))).toHaveLength(0);
  });

  test("последняя реплика обычная (раньше была о входящем) — режима нет, ленту не спрашиваем", async () => {
    const { server } = withHistory(() => null, (m) => m.id);
    const before = server.calls("GET", "/couple/messages").length;
    await openChat(server);
    await flush();
    expect(replyNote()).toBeNull();
    // Главный экран спрашивает ленту сам; чат — нет.
    expect(server.calls("GET", "/couple/messages").length - before).toBe(1);
  });

  test("ответ на входящее уже отправлен — режим не восстанавливается", async () => {
    const { server, m1 } = withHistory((m) => m.id);
    server.addFeed({ author: "me", original: "Мой ответ", status: "processing", reply_to_id: m1.id });
    await openChat(server);
    await flush();
    expect(replyNote()).toBeNull();
  });

  test("входящего нет в ленте (пара распалась, недоступно) или оно answered — режима нет", async () => {
    const a = withHistory((m) => m.id);
    a.server.feed = [];
    await openChat(a.server);
    await flush();
    expect(replyNote()).toBeNull();
    cleanup();
    const b = withHistory((m) => m.id);
    b.m1.status = "answered";
    await openChat(b.server);
    await flush();
    expect(replyNote()).toBeNull();
  });

  test("человек в этой сессии уже выбрал другое входящее — его выбор остаётся", async () => {
    const { server, m1 } = withHistory((m) => m.id);
    const m2 = server.addFeed({ author: "partner", original: "Новое входящее", status: "delivered" });
    const r = await start(server);
    await toFeed(r);
    await replyTo(r, m2);
    await flush();
    expect(replyNote()).toHaveAttribute("data-reply-to", m2.id);
    expect(replyNote()).not.toHaveAttribute("data-reply-to", m1.id);
  });

  test("«Не отвечать на него» после восстановления — режим снят и не возвращается в этой сессии", async () => {
    const { server, m1 } = withHistory((m) => m.id);
    const r = await openChat(server);
    await waitFor(() => expect(replyNote()).toHaveAttribute("data-reply-to", m1.id));
    await r.user.click(screen.getByRole("button", { name: "Не отвечать на него" }));
    await r.pressBack();
    await heading("Вы пара");
    await r.pressMain();
    await heading("Твой агент");
    await flush();
    expect(replyNote()).toBeNull();
    await say(r, "Обычная");
    expect((posts(r)[0].body as Record<string, unknown>).about_message_id).toBeUndefined();
  });

  test("ошибка ленты при восстановлении — режима нет, чат работает", async () => {
    const { server } = withHistory((m) => m.id);
    const r = await start(server);
    server.inject("GET", "/couple/messages", 503, { code: "service_unavailable", message: "Недоступно" });
    await r.pressMain();
    await heading("Твой агент");
    await flush();
    expect(replyNote()).toBeNull();
    await say(r, "Реплика");
    expect(server.chat.filter((m) => m.author === "owner")).toHaveLength(3);
  });
});

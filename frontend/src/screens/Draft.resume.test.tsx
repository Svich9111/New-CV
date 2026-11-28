/**
 * A4, задача 3.4, раунд 4 — возврат к незавершённому черновику (предложение A1 № 3, MINOR-5; АР-58 п.3) на заглушке
 * по контракту `GET /drafts?status=draft`. Экран черновика без черновика в памяти сессии сначала ищет свой
 * незавершённый с тем же `replyTo`; ничего не отправляется без «Отправить»; опоздавшие ответы не подменяют показанный
 * черновик. Тексты выдуманные.
 */
import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import { FakeServer, type FeedRow } from "../test/fakeApi";
import { heading, renderApp, type Rendered } from "../test/renderApp";

afterEach(cleanup);

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  server.addChat("owner", "Мне обидно, что ужин опять отменился");
  server.addChat("agent", "Слышу, как тебе обидно.");
  return server;
}

const field = () => screen.getByLabelText("Текст сообщения партнёру") as HTMLTextAreaElement;
const flush = () => act(async () => new Promise((r) => setTimeout(r, 20)));
const lists = (s: FakeServer) => s.log.filter((l) => l.method === "GET" && l.path === "/drafts");
const creates = (s: FakeServer) => s.calls("POST", "/drafts");
const sends = (s: FakeServer) => s.log.filter((l) => l.method === "POST" && l.path.endsWith("/send"));
const RESUMED = "Это черновик, который ты начал(а) раньше.";

async function toChat(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.pressMain();
  await heading("Твой агент");
  return r;
}

async function openNew(server: FakeServer): Promise<Rendered> {
  const r = await toChat(server);
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await heading("Черновик");
  await screen.findByLabelText("Текст сообщения партнёру");
  return r;
}

async function openReply(server: FakeServer, row: FeedRow): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
  await heading("Сообщения пары");
  const li = await waitFor(() => document.querySelector(`[data-id="${row.id}"]`) as HTMLElement);
  await r.user.click(within(li).getByRole("button", { name: "Ответить с агентом" }));
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Подготовить ответ" }));
  await heading("Ответ партнёру");
  await screen.findByLabelText("Текст сообщения партнёру");
  return r;
}

test("перезапуск после правки: незавершённый черновик показан вместо нового; ничего не отправлено до «Отправить»", async () => {
  const server = pairedServer();
  const d = server.addDraft({ text: "Начатый раньше черновик", version: 3 });
  const r = await openNew(server);
  expect(field().value).toBe("Начатый раньше черновик");
  expect(screen.getAllByText(RESUMED).length).toBeGreaterThan(0);
  expect(lists(server)).toHaveLength(1);
  expect(lists(server)[0].query).toBe("?status=draft&limit=50");
  expect(creates(server)).toHaveLength(0);
  await flush();
  expect(sends(server)).toHaveLength(0);
  expect(server.feed).toHaveLength(0);
  // «Отправить» — его id и версия.
  await r.pressMain();
  await heading("Сообщения пары");
  expect(sends(server).map((l) => [l.path, l.body])).toEqual([[`/drafts/${d.id}/send`, { expected_version: 3 }]]);
});

test("ответ на входящее — черновик с тем же reply_to_id, а не черновик нового сообщения или другого ответа", async () => {
  const server = pairedServer();
  const m1 = server.addFeed({ author: "partner", original: "Входящее 1", status: "read" });
  const m2 = server.addFeed({ author: "partner", original: "Входящее 2", status: "read" });
  server.addDraft({ text: "Ответ на второе", reply_to_id: m2.id });
  const mine = server.addDraft({ text: "Ответ на первое", reply_to_id: m1.id });
  server.addDraft({ text: "Новое сообщение", reply_to_id: null });
  await openReply(server, m1);
  expect(field().value).toBe(mine.text);
  expect(creates(server)).toHaveLength(0);
});

test("новое сообщение — только черновик без reply_to_id; черновики ответов не подставляются", async () => {
  const server = pairedServer();
  const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
  server.addDraft({ text: "Ответ на входящее", reply_to_id: m1.id });
  server.draftReply({ kind: "draft", text: "Свежий черновик" });
  await openNew(server);
  expect(field().value).toBe("Свежий черновик");
  expect(screen.queryByText(RESUMED)).toBeNull();
  expect(creates(server)).toHaveLength(1);
  expect(creates(server)[0].body).toEqual({});
});

test("несколько подходящих — последний изменённый (первый в ответе сервера)", async () => {
  const server = pairedServer();
  const older = server.addDraft({ text: "Старый вариант" });
  server.addDraft({ text: "Более новый" });
  // Старый правили последним (с другого устройства): он теперь первый в списке.
  const r0 = renderApp({ server });
  await heading("Вы пара");
  await r0.api.draftPatch(older.id, "Старый, но правленный последним", 1);
  cleanup();
  await openNew(server);
  expect(field().value).toBe("Старый, но правленный последним");
  expect(creates(server)).toHaveLength(0);
});

test("отправленные, отклонённые и остановленные не возвращаются — новый POST /drafts", async () => {
  const server = pairedServer();
  for (const status of ["sent", "rejected", "blocked", "approved"] as const) server.addDraft({ text: `Закрытый ${status}`, status });
  server.draftReply({ kind: "draft", text: "Новый" });
  await openNew(server);
  expect(field().value).toBe("Новый");
  expect(creates(server)).toHaveLength(1);
});

for (const [name, fail] of [
  ["503", (s: FakeServer) => s.inject("GET", "/drafts", 503, { code: "service_unavailable", message: "Недоступно" })],
  ["обрыв связи", (s: FakeServer) => s.failNetwork("GET", "/drafts")],
  ["ответ не по схеме", (s: FakeServer) => s.inject("GET", "/drafts", 200, { items: [{ kind: "draft", id: "x" }] })],
  ["черновик не в статусе draft", (s: FakeServer) => s.inject("GET", "/drafts", 200, { items: [{ kind: "draft", id: "d0000000-0000-4000-8000-0000000000aa", text: "Отправленный", version: 1, status: "sent", reply_to_id: null }] })],
] as const) {
  test(`список не получен (${name}) — новый черновик, как раньше; подмены нет`, async () => {
    const server = pairedServer();
    fail(server);
    server.draftReply({ kind: "draft", text: "Новый после сбоя списка" });
    await openNew(server);
    expect(field().value).toBe("Новый после сбоя списка");
    expect(creates(server)).toHaveLength(1);
    expect(sends(server)).toHaveLength(0);
  });
}

test("черновик в памяти сессии — без GET /drafts", async () => {
  const server = pairedServer();
  const r = await openNew(server);
  expect(lists(server)).toHaveLength(1);
  await r.pressBack();
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await heading("Черновик");
  await screen.findByLabelText("Текст сообщения партнёру");
  expect(lists(server)).toHaveLength(1);
  expect(creates(server)).toHaveLength(1);
});

test("MINOR-5: черновик ответа, вытесненный из памяти новым сообщением, находится при возврате к ответу", async () => {
  const server = pairedServer();
  const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
  server.draftReply({ kind: "draft", text: "Ответ на входящее" });
  const r = await openReply(server, m1);
  await r.user.type(field(), " (правка не сохранена)");
  await r.pressBack();
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Не отвечать на него" }));
  server.draftReply({ kind: "draft", text: "Обычное сообщение" });
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await waitFor(() => expect(field().value).toBe("Обычное сообщение"));
  await r.pressBack();
  await heading("Твой агент");
  await r.pressBack();
  await heading("Сообщения пары");
  const li = document.querySelector(`[data-id="${m1.id}"]`) as HTMLElement;
  await r.user.click(within(li).getByRole("button", { name: "Ответить с агентом" }));
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Подготовить ответ" }));
  await heading("Ответ партнёру");
  // Сервер хранит последнюю сохранённую версию: правка в памяти уходила только с «Отправить».
  await waitFor(() => expect(field().value).toBe("Ответ на входящее"));
  expect(creates(server)).toHaveLength(2);
  expect(sends(server)).toHaveLength(0);
});

/** Задержать ответ на первый подходящий запрос (сервер его уже обработал), пока тест не отпустит. */
function holdOnce(server: FakeServer, method: string, re: RegExp) {
  const orig = server.fetch;
  let release!: () => void;
  const open = new Promise<void>((r) => (release = r));
  let on = true;
  server.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const res = await orig(input, init);
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, "http://app.test");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    if (on && (init.method ?? "GET").toUpperCase() === method && re.test(path)) {
      on = false;
      await open;
    }
    return res;
  };
  return { release: () => release() };
}

test("BLOCKER-1: опоздавший GET /drafts прежнего экрана не подменяет показанный черновик; «Отправить» — показанный", async () => {
  const server = pairedServer();
  const m1 = server.addFeed({ author: "partner", original: "Входящее", status: "read" });
  const stale = server.addDraft({ text: "Незавершённый ответ А", reply_to_id: m1.id });
  const hold = holdOnce(server, "GET", /^\/drafts$/);
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
  await heading("Сообщения пары");
  const li = await waitFor(() => document.querySelector(`[data-id="${m1.id}"]`) as HTMLElement);
  await r.user.click(within(li).getByRole("button", { name: "Ответить с агентом" }));
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Подготовить ответ" }));
  await heading("Ответ партнёру");
  await r.pressBack();
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Не отвечать на него" }));
  server.draftReply({ kind: "draft", text: "Черновик Б" });
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await waitFor(() => expect(field().value).toBe("Черновик Б"));
  hold.release();
  await flush();
  expect(field().value).toBe("Черновик Б");
  await r.pressMain();
  await heading("Сообщения пары");
  const b = [...server.draftRows.values()].find((d) => d.text === "Черновик Б")!;
  expect(sends(server).map((l) => l.path)).toEqual([`/drafts/${b.id}/send`]);
  expect(server.draftRows.get(stale.id)!.status).toBe("draft");
});

test("уход и возврат, пока идёт поиск незавершённого: один GET /drafts и один POST /drafts", async () => {
  const server = pairedServer();
  const hold = holdOnce(server, "GET", /^\/drafts$/);
  const r = await toChat(server);
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await heading("Черновик");
  await r.pressBack();
  await heading("Твой агент");
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await heading("Черновик");
  hold.release();
  await screen.findByLabelText("Текст сообщения партнёру");
  await flush();
  expect(lists(server)).toHaveLength(1);
  expect(creates(server)).toHaveLength(1);
  expect(sends(server)).toHaveLength(0);
});

test("кризис на «Другом варианте» — прежний черновик (на сервере ещё draft) не предлагается снова в этой сессии", async () => {
  const server = pairedServer();
  const r = await openNew(server);
  const id = [...server.draftRows.keys()][0];
  server.draftReply({ kind: "crisis", text: "Протокол помощи" });
  await r.user.click(screen.getByRole("button", { name: "Другой вариант" }));
  await screen.findByText("Протокол помощи");
  expect(server.draftRows.get(id)!.status).toBe("draft");
  await r.pressBack();
  await heading("Твой агент");
  server.draftReply({ kind: "draft", text: "Совсем новый" });
  await r.user.click(screen.getByRole("button", { name: "Подготовить сообщение" }));
  await waitFor(() => expect(field().value).toBe("Совсем новый"));
  expect(sends(server)).toHaveLength(0);
});

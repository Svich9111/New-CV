/**
 * A4, задача 3.4, раунд 4 — «Отправить снова» (Б-86, АР-58 п.2; ТЗ §2 п.2) на заглушке по контракту
 * `POST /couple/messages/{id}/resend`. Тот же одобренный текст снова в конвейер — только по нажатию автора, один
 * запрос при двойном нажатии. Тексты выдуманные.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import { FakeServer } from "../test/fakeApi";
import { heading, renderApp, type Rendered } from "../test/renderApp";

function pairedServer(): FakeServer {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  return server;
}

async function openFeed(server: FakeServer): Promise<Rendered> {
  const r = renderApp({ server });
  await heading("Вы пара");
  await r.user.click(screen.getByRole("button", { name: /Сообщения пары/ }));
  await heading("Сообщения пары");
  await waitFor(() => expect(screen.queryByText("Загружаем сообщения…")).toBeNull());
  return r;
}

const item = (id: string) => document.querySelector(`[data-id="${id}"]`) as HTMLElement;
const resends = (r: Rendered) => r.server.log.filter((l) => l.method === "POST" && l.path.endsWith("/resend"));
const button = (id: string) => within(item(id)).getByRole("button", { name: /Отправить снова|Отправляем снова/ });

/** Задержать ответы на `resend` (сервер запрос уже обработал), пока тест не отпустит. */
function holdResend(server: FakeServer) {
  const orig = server.fetch;
  let release!: () => void;
  const open = new Promise<void>((r) => (release = r));
  server.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const res = await orig(input, init);
    if (String(input).endsWith("/resend")) await open;
    return res;
  };
  return { release: () => release() };
}

for (const reason of ["pipeline_error", "attempts_exhausted"] as const) {
  test(`${reason}: «Отправить снова» — один запрос без тела, статус «Обрабатывается», тот же текст; черновика нет`, async () => {
    const server = pairedServer();
    const row = server.addFeed({ author: "me", original: "Мой одобренный текст", status: "withheld", withheld_reason: reason });
    const r = await openFeed(server);
    await r.user.click(button(row.id));
    await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
    expect(item(row.id)).toHaveTextContent("Обрабатывается");
    expect(within(item(row.id)).getByText("Мой одобренный текст")).toBeInTheDocument();
    expect(within(item(row.id)).queryByRole("button", { name: "Отправить снова" })).toBeNull();
    expect(resends(r)).toEqual([expect.objectContaining({ path: `/couple/messages/${row.id}/resend`, body: undefined })]);
    expect(server.resent.get(row.id)).toBe(1);
    expect(server.calls("POST", "/drafts")).toHaveLength(0);
    expect(r.tg!.haptics).toContain("notify:success");
    expect(document.querySelector("[data-resend-live]")).toHaveTextContent("Обрабатывается");
  });
}

test("двойное нажатие, пока запрос идёт, — один запрос; кнопка недоступна с подписью", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
  const hold = holdResend(server);
  const r = await openFeed(server);
  const b = button(row.id);
  await r.user.dblClick(b);
  await r.user.click(b);
  expect(resends(r)).toHaveLength(1);
  expect(button(row.id)).toBeDisabled();
  expect(button(row.id)).toHaveTextContent("Отправляем снова…");
  hold.release();
  await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
  expect(resends(r)).toHaveLength(1);
  expect(server.resent.get(row.id)).toBe(1);
});

test("409 not_resendable — понятный текст, «Подготовить заново» ведёт в чат, ничего не изменено", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", original: "Текст", status: "withheld", withheld_reason: "attempts_exhausted" });
  server.inject("POST", `/couple/messages/${row.id}/resend`, 409, {
    code: "not_resendable",
    message: "Это сообщение нельзя отправить снова — подготовьте ответ заново вместе с агентом",
  });
  const r = await openFeed(server);
  await r.user.click(button(row.id));
  const alert = await within(item(row.id)).findByRole("alert");
  expect(alert).toHaveTextContent("Это сообщение нельзя отправить снова. Можно подготовить его заново вместе с агентом.");
  expect(item(row.id)).toHaveAttribute("data-status", "withheld");
  expect(within(item(row.id)).queryByRole("button", { name: "Отправить снова" })).toBeNull();
  await r.user.click(within(item(row.id)).getByRole("button", { name: "Подготовить заново" }));
  await heading("Твой агент");
  expect(resends(r)).toHaveLength(1);
  expect(server.calls("POST", "/drafts")).toHaveLength(0);
});

test("404 — лента загружается заново, пояснение; сообщения больше нет", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
  const r = await openFeed(server);
  expect(server.calls("GET", "/couple/messages")).toHaveLength(2); // главный экран + лента
  // Пока экран открыт, сообщение исчезло из ленты (например, пара распалась и создана новая).
  server.feed = server.feed.filter((f) => f.id !== row.id);
  await r.user.click(button(row.id));
  await waitFor(() => expect(item(row.id)).toBeNull());
  expect(document.querySelector(".note")).toHaveTextContent("Этого сообщения больше нет в ленте пары — лента обновлена.");
  expect(document.querySelector("[data-resend-live]")).toHaveTextContent("Этого сообщения больше нет в ленте пары");
  expect(server.calls("GET", "/couple/messages")).toHaveLength(3);
});

test("обрыв связи — подпись, кнопка остаётся; повтор нажатием — сообщение поставлено один раз", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
  const r = await openFeed(server);
  server.failNetwork("POST", `/couple/messages/${row.id}/resend`);
  await r.user.click(button(row.id));
  const alert = await within(item(row.id)).findByRole("alert");
  expect(alert).toHaveTextContent("Нет связи с сервером");
  expect(r.tg!.haptics).toContain("notify:error");
  await r.user.click(button(row.id));
  await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
  expect(server.resent.get(row.id)).toBe(1);
});

test("повтор после ответа, который не дошёл: сервер отдаёт текущее состояние без второй постановки", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
  const r = await openFeed(server);
  // Сервер поставил сообщение в конвейер, а ответ потерялся (502 прокси).
  Object.assign(row, { status: "processing", withheld_reason: null });
  server.resent.set(row.id, 1);
  server.inject("POST", `/couple/messages/${row.id}/resend`, 502, undefined);
  await r.user.click(button(row.id));
  await within(item(row.id)).findByRole("alert");
  await r.user.click(button(row.id));
  await waitFor(() => expect(item(row.id)).toHaveAttribute("data-status", "processing"));
  expect(server.resent.get(row.id)).toBe(1);
});

test("ответ не того вида (не своё сообщение) — «Сервер ответил непонятно», статус прежний", async () => {
  const server = pairedServer();
  const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
  const other = server.addFeed({ author: "partner", status: "delivered" });
  server.inject("POST", `/couple/messages/${row.id}/resend`, 202, server.view(other));
  const r = await openFeed(server);
  await r.user.click(button(row.id));
  expect(await within(item(row.id)).findByRole("alert")).toHaveTextContent("Сервер ответил непонятно");
  expect(item(row.id)).toHaveAttribute("data-status", "withheld");
});

test("кнопки нет у safety, model_refusal, доставленных и у сообщений партнёра; показ ленты ничего не шлёт", async () => {
  const server = pairedServer();
  const rows = [
    server.addFeed({ author: "me", status: "withheld", withheld_reason: "safety", withheld_crisis: "violence" }),
    server.addFeed({ author: "me", status: "withheld", withheld_reason: "model_refusal" }),
    server.addFeed({ author: "me", status: "delivered" }),
    server.addFeed({ author: "me", status: "processing" }),
    server.addFeed({ author: "partner", status: "delivered" }),
  ];
  const r = await openFeed(server);
  await act(async () => new Promise((res) => setTimeout(res, 20)));
  for (const row of rows) expect(within(item(row.id)).queryByRole("button", { name: "Отправить снова" })).toBeNull();
  expect(resends(r)).toHaveLength(0);
});

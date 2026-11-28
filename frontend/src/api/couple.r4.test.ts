/**
 * A4, задача 3.4, раунд 4 (АР-58) — проверки контракта на клиенте: `GET /drafts?status=draft` (`isDraftList`, выбор
 * черновика `pickOpenDraft`), `ChatMessage.about_message_id`, `POST /chat/messages {about_message_id}`,
 * `POST /couple/messages/{id}/resend`; заглушка — по контракту. Тексты выдуманные.
 */
import { Api, ApiError } from "./client";
import { isChatMessage } from "./chat";
import { isDraftList, pickOpenDraft } from "./couple";
import { errorText } from "./messages";
import type { Draft } from "./types";
import { FakeServer, delta, done } from "../test/fakeApi";
import { INIT_DATA } from "../test/fakeTelegram";

const d = (n: number, extra: Partial<Draft> = {}): Draft => ({
  kind: "draft",
  id: `d0000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
  text: `Черновик ${n}`,
  version: 1,
  status: "draft",
  reply_to_id: null,
  ...extra,
});
const R1 = "e0000000-0000-4000-8000-000000000001";
const R2 = "e0000000-0000-4000-8000-000000000002";

describe("isDraftList", () => {
  test("по контракту — да; пустой список — да", () => {
    expect(isDraftList({ items: [] })).toBe(true);
    expect(isDraftList({ items: [d(1), d(2, { reply_to_id: R1 })] })).toBe(true);
  });
  test.each([
    ["не объект", []],
    ["нет items", {}],
    ["items не массив", { items: d(1) }],
    ["запись не Draft", { items: [{ ...d(1), version: 0 }] }],
    ["статус не draft", { items: [d(1, { status: "sent" })] }],
    ["повтор id (регистр не важен)", { items: [d(1), { ...d(1), id: d(1).id.toUpperCase() }] }],
  ])("%s — нет", (_n, v) => {
    expect(isDraftList(v)).toBe(false);
  });
});

describe("pickOpenDraft — правило выбора («Заметки A4 (раунд 4)»)", () => {
  const list = [d(1, { reply_to_id: R2 }), d(2), d(3, { reply_to_id: R1 }), d(4), d(5, { reply_to_id: R1 })];
  test("новое сообщение — первый без reply_to_id (последний изменённый)", () => {
    expect(pickOpenDraft(list, null)?.id).toBe(d(2).id);
  });
  test("ответ — первый с тем же reply_to_id (регистр id не важен)", () => {
    expect(pickOpenDraft(list, R1)?.id).toBe(d(3).id);
    expect(pickOpenDraft(list, R1.toUpperCase())?.id).toBe(d(3).id);
    expect(pickOpenDraft(list, R2)?.id).toBe(d(1).id);
  });
  test("закрытые кризисом в сессии пропускаются; нет подходящего — null", () => {
    expect(pickOpenDraft(list, R1, new Set([d(3).id]))?.id).toBe(d(5).id);
    expect(pickOpenDraft(list, "e0000000-0000-4000-8000-000000000009")).toBeNull();
    expect(pickOpenDraft([], null)).toBeNull();
  });
});

describe("ChatMessage.about_message_id", () => {
  const base = { id: "m1", text: "Т", created_at: "2026-11-20T10:00:00Z", client_message_id: null, reply_to: null, crisis: false };
  test("у реплики владельца — id, null или нет поля", () => {
    expect(isChatMessage({ ...base, author: "owner", about_message_id: R1 })).toBe(true);
    expect(isChatMessage({ ...base, author: "owner", about_message_id: null })).toBe(true);
    expect(isChatMessage({ ...base, author: "owner" })).toBe(true);
  });
  test("у ответа агента — только null или нет поля; пустая строка и не строка — нет", () => {
    expect(isChatMessage({ ...base, author: "agent", about_message_id: null })).toBe(true);
    expect(isChatMessage({ ...base, author: "agent", about_message_id: R1 })).toBe(false);
    expect(isChatMessage({ ...base, author: "owner", about_message_id: "" })).toBe(false);
    expect(isChatMessage({ ...base, author: "owner", about_message_id: 7 })).toBe(false);
  });
});

async function api(setup?: (s: FakeServer) => void) {
  const server = new FakeServer().onboarded().pendingCouple();
  server.partnerAccepts();
  setup?.(server);
  const a = new Api({ initData: () => INIT_DATA, fetch: server.fetch });
  await a.login();
  return { a, server };
}
const code = async (p: Promise<unknown>) => {
  try {
    await p;
    return "ok";
  } catch (e) {
    return e instanceof ApiError ? `${e.status} ${e.code}` : "other";
  }
};

describe("Api.draftList", () => {
  test("запрос — status=draft и limit; ответ — черновики от последних изменённых", async () => {
    const { a, server } = await api((s) => {
      s.addDraft({ text: "Первый" });
      s.addDraft({ text: "Второй" });
      s.addDraft({ text: "Отправленный", status: "sent" });
    });
    const items = await a.draftList();
    expect(items.map((x) => x.text)).toEqual(["Второй", "Первый"]);
    expect(server.calls("GET", "/drafts")[0].query).toBe("?status=draft&limit=50");
  });
  test("ответ не по схеме — bad_response", async () => {
    const { a } = await api((s) => s.inject("GET", "/drafts", 200, { items: [d(1, { status: "rejected" })] }));
    expect(await code(a.draftList())).toBe("200 bad_response");
  });
  test("заглушка: status обязателен и только draft, limit 1–50", async () => {
    const { server } = await api();
    const get = (q: string) => server.fetch(`/api/v1/drafts${q}`, { headers: { Authorization: `Bearer ${server.token}` } }).then((r) => r.status);
    expect(await get("")).toBe(422);
    expect(await get("?status=sent")).toBe(422);
    expect(await get("?status=draft&limit=51")).toBe(422);
    expect(await get("?status=draft&limit=0")).toBe(422);
    expect(await get("?status=draft")).toBe(200);
  });
});

describe("Api.chatSend — about_message_id", () => {
  test("с входящим — поле в теле; заглушка хранит его у реплики", async () => {
    const { a, server } = await api();
    const m1 = server.addFeed({ author: "partner", status: "read" });
    server.reply({ steps: [delta("Да."), done()] });
    const key = "33333333-3333-4333-8333-333333333333";
    await a.chatSend("Про входящее", { onDelta: () => undefined, clientMessageId: key, aboutMessageId: m1.id });
    expect(server.calls("POST", "/chat/messages")[0].body).toEqual({ text: "Про входящее", client_message_id: key, about_message_id: m1.id });
    expect(server.ownerByKey(key)!.about_message_id).toBe(m1.id);
  });
  test("null — поля в теле нет", async () => {
    const { a, server } = await api();
    await a.chatSend("Обычная", { onDelta: () => undefined, aboutMessageId: null });
    expect(server.calls("POST", "/chat/messages")[0].body).toEqual({ text: "Обычная" });
  });
  test("заглушка: недоставленное входящее — 422 bad_reply_target, ничего не сохранено; тот же ключ с другим входящим — 422 validation_error", async () => {
    const { a, server } = await api();
    const mine = server.addFeed({ author: "me", status: "delivered" });
    const m1 = server.addFeed({ author: "partner", status: "read" });
    const m2 = server.addFeed({ author: "partner", status: "read" });
    const key = "44444444-4444-4444-8444-444444444444";
    expect(await code(a.chatSend("Т", { onDelta: () => undefined, clientMessageId: key, aboutMessageId: mine.id }))).toBe("422 bad_reply_target");
    expect(server.chat).toHaveLength(0);
    await a.chatSend("Т", { onDelta: () => undefined, clientMessageId: key, aboutMessageId: m1.id });
    expect(await code(a.chatSend("Т", { onDelta: () => undefined, clientMessageId: key, aboutMessageId: m2.id }))).toBe("422 validation_error");
    expect(await code(a.chatSend("Т", { onDelta: () => undefined, clientMessageId: key }))).toBe("422 validation_error");
  });
  test("текст для 422 bad_reply_target в чате — свой, на «ты»", () => {
    expect(errorText("bad_reply_target", "Ответить можно только на полученное сообщение", undefined, "chatSend")).toMatch(/режим ответа снят/);
  });
});

describe("Api.messageResend", () => {
  test("202 — своё сообщение processing; повтор — 202 без второй постановки; тела нет", async () => {
    const { a, server } = await api();
    const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
    const m = await a.messageResend(row.id);
    expect(m.status).toBe("processing");
    expect((await a.messageResend(row.id)).status).toBe("processing");
    expect(server.resent.get(row.id)).toBe(1);
    expect(server.calls("POST", `/couple/messages/${row.id}/resend`).map((l) => l.body)).toEqual([undefined, undefined]);
  });
  test.each(["safety", "model_refusal"] as const)("%s — 409 not_resendable", async (reason) => {
    const { a, server } = await api();
    const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: reason });
    expect(await code(a.messageResend(row.id))).toBe("409 not_resendable");
    expect(server.feed[0].status).toBe("withheld");
  });
  test("чужое и несуществующее — 404", async () => {
    const { a, server } = await api();
    const p = server.addFeed({ author: "partner", status: "delivered" });
    expect(await code(a.messageResend(p.id))).toBe("404 not_found");
    expect(await code(a.messageResend("e0000000-0000-4000-8000-0000000000ff"))).toBe("404 not_found");
  });
  test("ответ не 202, не своё или чужой id — bad_response", async () => {
    const { a, server } = await api();
    const row = server.addFeed({ author: "me", status: "withheld", withheld_reason: "pipeline_error" });
    const other = server.addFeed({ author: "me", status: "processing" });
    server.inject("POST", `/couple/messages/${row.id}/resend`, 200, server.view(other));
    expect(await code(a.messageResend(row.id))).toBe("200 bad_response");
    server.inject("POST", `/couple/messages/${row.id}/resend`, 202, server.view(other));
    expect(await code(a.messageResend(row.id))).toBe("202 bad_response");
  });
});

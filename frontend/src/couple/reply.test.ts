import { describe, expect, test } from "vitest";
import type { Api } from "../api/client";
import type { CoupleFeed } from "../api/types";
import { restoreReply } from "./reply";
import { CoupleSession } from "./session";

const INC = "11111111-1111-4111-8111-111111111111";

const feed = (): CoupleFeed =>
  ({
    items: [{ id: INC, direction: "incoming", status: "read", sent_at: "2026-11-27T10:00:00Z", reply_to_id: null }],
    next_cursor: null,
  }) as unknown as CoupleFeed;

/** Лента, ответ которой держится до `release()`: гонка «реплика ушла, пока восстановление ждёт ленту». */
function heldApi() {
  let release!: () => void;
  let calls = 0;
  const gate = new Promise<void>((r) => (release = r));
  const api = {
    coupleMessages: async () => {
      calls += 1;
      await gate;
      return feed();
    },
  } as unknown as Api;
  return { api, release: () => release(), calls: () => calls };
}

describe("restoreReply: реплика этой сессии отменяет восстановление (A8-0022-2)", () => {
  test("без реплик в сессии — режим восстановлен по последней своей реплике", async () => {
    const couple = new CoupleSession();
    const h = heldApi();
    const p = restoreReply(couple, h.api, INC, () => false);
    h.release();
    await p;
    expect(couple.reply?.id).toBe(INC);
  });

  test("реплика отправлена, пока лента грузилась, — режим не включается", async () => {
    const couple = new CoupleSession();
    const h = heldApi();
    let sent = false;
    const p = restoreReply(couple, h.api, INC, () => sent);
    expect(h.calls()).toBe(1);
    sent = true;
    h.release();
    await p;
    expect(couple.reply).toBeNull();
    expect(couple.replySeq).toBe(0);
  });

  test("реплика отправлена до восстановления — ленту не запрашиваем, режима нет", async () => {
    const couple = new CoupleSession();
    const h = heldApi();
    h.release();
    await restoreReply(couple, h.api, INC, () => true);
    expect(h.calls()).toBe(0);
    expect(couple.reply).toBeNull();
  });
});

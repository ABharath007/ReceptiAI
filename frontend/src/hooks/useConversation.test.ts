import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../lib/api/client";
import {
  getConversationHistory,
  getPublicBusiness,
  sendChatMessage,
} from "../lib/api/client";
import { generateIdempotencyKey } from "../lib/utils";
import { useConversation } from "./useConversation";

vi.mock("../lib/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/api/client")>();
  return {
    ...actual,
    getPublicBusiness: vi.fn(),
    getConversationHistory: vi.fn(),
    sendChatMessage: vi.fn(),
  };
});

vi.mock("../lib/utils", () => ({
  generateIdempotencyKey: vi.fn(),
}));

const mockedBusiness = vi.mocked(getPublicBusiness);
const mockedHistory = vi.mocked(getConversationHistory);
const mockedSend = vi.mocked(sendChatMessage);
const mockedKey = vi.mocked(generateIdempotencyKey);

const BUSINESS = {
  slug: "clinic-one",
  name: "Clinic One",
  industry: "Health",
};

function apiOk<T>(data: T) {
  return { data, status: 200, idempotencyReplayed: false, retryAfter: null };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function renderReadyConversation(slug = "clinic-one") {
  mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
  mockedHistory.mockResolvedValue(apiOk({ messages: [] }));
  const view = renderHook(() => useConversation(slug));
  await waitFor(() => expect(view.result.current.phase).toBe("ready"));
  return view;
}

describe("useConversation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockedKey.mockReturnValue("idem-key-1");
  });

  it("loads business and ordered history on initialization", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(
      apiOk({
        messages: [
          { sender: "user", message: "First", sequence_no: 1 },
          { sender: "assistant", message: "Second", sequence_no: 2 },
          { sender: "user", message: "Third", sequence_no: 3 },
        ],
      }),
    );

    const view = renderHook(() => useConversation("clinic-one"));

    await waitFor(() => expect(view.result.current.phase).toBe("ready"));
    expect(view.result.current.business).toEqual(BUSINESS);
    expect(
      view.result.current.messages.map((m) => [m.role, m.text]),
    ).toEqual([
      ["user", "First"],
      ["assistant", "Second"],
      ["user", "Third"],
    ]);
    expect(mockedBusiness).toHaveBeenCalledWith("clinic-one");
    expect(mockedHistory).toHaveBeenCalledWith("clinic-one");
    expect(view.result.current.canSend).toBe(true);
  });

  it("treats history 401 as an empty conversation for a new visitor", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockRejectedValue(new ApiError(401, "auth required"));

    const view = renderHook(() => useConversation("clinic-one"));

    await waitFor(() => expect(view.result.current.phase).toBe("ready"));
    expect(view.result.current.messages).toEqual([]);
    expect(view.result.current.historyWarning).toBeNull();
    expect(view.result.current.canSend).toBe(true);
  });

  it("treats history 404 as a stale session, surfaced as a warning", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockRejectedValue(new ApiError(404, "session not found"));

    const view = renderHook(() => useConversation("clinic-one"));

    await waitFor(() => expect(view.result.current.phase).toBe("ready"));
    expect(view.result.current.messages).toEqual([]);
    expect(view.result.current.historyWarning).toBeTruthy();
  });

  it("shows an init error for an unknown business without loading history", async () => {
    mockedBusiness.mockRejectedValue(new ApiError(404, "Business not found"));

    const view = renderHook(() => useConversation("missing-slug"));

    await waitFor(() => expect(view.result.current.phase).toBe("error"));
    expect(view.result.current.initError).toBe("Business not found");
    expect(view.result.current.canSend).toBe(false);
    expect(view.result.current.messages).toEqual([]);
    // No session or conversation is created for an unknown business.
    expect(mockedHistory).not.toHaveBeenCalled();
    expect(mockedSend).not.toHaveBeenCalled();
  });

  it("shows an init error for an unverified business without loading history", async () => {
    mockedBusiness.mockRejectedValue(
      new ApiError(403, "Business is not verified"),
    );

    const view = renderHook(() => useConversation("unverified-slug"));

    await waitFor(() => expect(view.result.current.phase).toBe("error"));
    expect(view.result.current.initError).toBe("Business is not verified");
    expect(view.result.current.canSend).toBe(false);
    expect(mockedHistory).not.toHaveBeenCalled();
    expect(mockedSend).not.toHaveBeenCalled();
  });

  it("surfaces non-auth history failures as a recoverable init error", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockRejectedValue(new ApiError(500, "boom"));

    const view = renderHook(() => useConversation("clinic-one"));

    await waitFor(() => expect(view.result.current.phase).toBe("error"));
    expect(view.result.current.initError).toBe("boom");
    expect(view.result.current.canSend).toBe(false);
  });

  it("sends a message and appends the assistant reply", async () => {
    const view = await renderReadyConversation();
    mockedSend.mockResolvedValue(apiOk({ response: "Sure!" }));

    await act(async () => {
      await view.result.current.sendMessage("  Hello there  ");
    });

    expect(mockedSend).toHaveBeenCalledWith(
      { business_slug: "clinic-one", message: "Hello there" },
      "idem-key-1",
    );
    expect(
      view.result.current.messages.map((m) => [m.role, m.text]),
    ).toEqual([
      ["user", "Hello there"],
      ["assistant", "Sure!"],
    ]);
    expect(view.result.current.sending).toBe(false);
    expect(view.result.current.failure).toBeNull();
  });

  it("rejects empty and whitespace-only messages", async () => {
    const view = await renderReadyConversation();

    await act(async () => {
      await view.result.current.sendMessage("   ");
    });

    expect(mockedSend).not.toHaveBeenCalled();
    expect(view.result.current.messages).toEqual([]);
  });

  it("keeps the pending user message and failure details after a failed send", async () => {
    const view = await renderReadyConversation();
    mockedSend.mockRejectedValue(new ApiError(500, "server error"));

    await act(async () => {
      await view.result.current.sendMessage("Book me");
    });

    expect(view.result.current.sending).toBe(false);
    const userMessage = view.result.current.messages.find(
      (m) => m.role === "user",
    );
    expect(view.result.current.failure).toEqual({
      messageId: userMessage?.id,
      text: "Book me",
      idempotencyKey: "idem-key-1",
      detail: "server error",
      retryAfter: null,
    });
    expect(view.result.current.undeliveredIds.has(userMessage!.id)).toBe(
      true,
    );
  });

  it("exposes Retry-After from a failed send", async () => {
    const view = await renderReadyConversation();
    mockedSend.mockRejectedValue(
      new ApiError(409, "turn in progress", "2"),
    );

    await act(async () => {
      await view.result.current.sendMessage("Hello");
    });

    expect(view.result.current.failure?.retryAfter).toBe("2");
  });

  it("retries a failed message with the exact same idempotency key", async () => {
    const view = await renderReadyConversation();
    mockedSend
      .mockRejectedValueOnce(new ApiError(500, "boom"))
      .mockResolvedValueOnce(apiOk({ response: "Recovered" }));

    await act(async () => {
      await view.result.current.sendMessage("Retry me");
    });
    await act(async () => {
      await view.result.current.retrySend();
    });

    expect(mockedSend).toHaveBeenCalledTimes(2);
    expect(mockedSend.mock.calls[0][1]).toBe("idem-key-1");
    expect(mockedSend.mock.calls[1][1]).toBe("idem-key-1");
    expect(mockedSend.mock.calls[1][0]).toEqual({
      business_slug: "clinic-one",
      message: "Retry me",
    });
    expect(view.result.current.failure).toBeNull();
    expect(view.result.current.undeliveredIds.size).toBe(0);
    expect(view.result.current.messages.at(-1)).toEqual(
      expect.objectContaining({ role: "assistant", text: "Recovered" }),
    );
  });

  it("prevents concurrent submissions", async () => {
    const view = await renderReadyConversation();
    const pending = deferred<ReturnType<typeof apiOk<{ response: string }>>>();
    mockedSend.mockReturnValue(pending.promise);

    let first!: Promise<void>;
    let second!: Promise<void>;
    await act(async () => {
      first = view.result.current.sendMessage("First");
      second = view.result.current.sendMessage("Second");
      await Promise.resolve();
    });

    expect(mockedSend).toHaveBeenCalledTimes(1);
    expect(mockedSend.mock.calls[0][0].message).toBe("First");

    await act(async () => {
      pending.resolve(apiOk({ response: "Done" }));
      await Promise.all([first, second]);
    });
    expect(view.result.current.sending).toBe(false);
  });

  it("blocks sending until initialization completes", async () => {
    const businessPending = deferred<ReturnType<typeof apiOk<typeof BUSINESS>>>();
    mockedBusiness.mockReturnValue(businessPending.promise);
    mockedHistory.mockResolvedValue(apiOk({ messages: [] }));

    const view = renderHook(() => useConversation("clinic-one"));
    expect(view.result.current.phase).toBe("loading");
    expect(view.result.current.canSend).toBe(false);

    await act(async () => {
      await view.result.current.sendMessage("Too early");
    });
    expect(mockedSend).not.toHaveBeenCalled();

    await act(async () => {
      businessPending.resolve(apiOk(BUSINESS));
    });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));
  });

  it("ignores stale responses after a slug change", async () => {
    const slugOneHistory = deferred<
      Awaited<ReturnType<typeof mockedHistory>>
    >();
    mockedBusiness.mockImplementation((slug: string) =>
      Promise.resolve(
        apiOk({ ...BUSINESS, slug, name: `Biz ${slug}` }),
      ),
    );
    mockedHistory.mockImplementation((slug: string) =>
      slug === "one"
        ? slugOneHistory.promise
        : Promise.resolve(
            apiOk({
              messages: [
                {
                  sender: "assistant" as const,
                  message: "two-msg",
                  sequence_no: 1,
                },
              ],
            }),
          ),
    );

    const view = renderHook(({ slug }) => useConversation(slug), {
      initialProps: { slug: "one" },
    });

    view.rerender({ slug: "two" });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));
    expect(view.result.current.business?.name).toBe("Biz two");
    expect(view.result.current.messages.map((m) => m.text)).toEqual([
      "two-msg",
    ]);

    // Late response for the abandoned slug must not overwrite state.
    await act(async () => {
      slugOneHistory.resolve(
        apiOk({
          messages: [
            { sender: "user" as const, message: "stale", sequence_no: 9 },
          ],
        }),
      );
      await Promise.resolve();
    });
    expect(view.result.current.messages.map((m) => m.text)).toEqual([
      "two-msg",
    ]);
    expect(view.result.current.business?.name).toBe("Biz two");
  });

  it("does not let a stale send reset the new conversation's sending state", async () => {
    mockedBusiness.mockImplementation((slug: string) =>
      Promise.resolve(apiOk({ ...BUSINESS, slug })),
    );
    mockedHistory.mockResolvedValue(apiOk({ messages: [] }));

    const staleSend = deferred<
      Awaited<ReturnType<typeof mockedSend>>
    >();
    mockedSend.mockImplementation((request: { business_slug: string }) =>
      request.business_slug === "one"
        ? staleSend.promise
        : Promise.resolve(apiOk({ response: "two-reply" })),
    );

    const view = renderHook(({ slug }) => useConversation(slug), {
      initialProps: { slug: "one" },
    });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    let oldSend!: Promise<void>;
    await act(async () => {
      oldSend = view.result.current.sendMessage("old message");
      await Promise.resolve();
    });
    expect(view.result.current.sending).toBe(true);

    view.rerender({ slug: "two" });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    await act(async () => {
      await view.result.current.sendMessage("new message");
    });
    expect(view.result.current.sending).toBe(false);

    // Resolve the stale slug-one send last; it must not corrupt slug-two state.
    await act(async () => {
      staleSend.resolve(apiOk({ response: "old-reply" }));
      await oldSend;
      await Promise.resolve();
    });
    expect(
      view.result.current.messages.map((m) => m.text),
    ).toEqual(["new message", "two-reply"]);
    expect(view.result.current.sending).toBe(false);
    expect(view.result.current.failure).toBeNull();
  });

  it("marks the failed message id and discard clears retry eligibility", async () => {
    const view = await renderReadyConversation();
    mockedSend.mockRejectedValue(new ApiError(500, "boom"));

    await act(async () => {
      await view.result.current.sendMessage("Lost message");
    });

    const failedId = view.result.current.failure?.messageId;
    expect(failedId).toBeTruthy();
    expect(
      view.result.current.messages.some((m) => m.id === failedId),
    ).toBe(true);
    expect(view.result.current.undeliveredIds.has(failedId!)).toBe(true);

    act(() => {
      view.result.current.discardFailure();
    });
    expect(view.result.current.failure).toBeNull();
    // Dismiss removes retry eligibility but preserves undelivered status.
    expect(view.result.current.undeliveredIds.has(failedId!)).toBe(true);

    await act(async () => {
      await view.result.current.retrySend();
    });
    expect(mockedSend).toHaveBeenCalledTimes(1);
    expect(view.result.current.undeliveredIds.has(failedId!)).toBe(true);
  });

  it("clears undelivered status only after the message is delivered", async () => {
    const view = await renderReadyConversation();
    mockedSend
      .mockRejectedValueOnce(new ApiError(500, "boom"))
      .mockResolvedValueOnce(apiOk({ response: "Delivered" }));

    await act(async () => {
      await view.result.current.sendMessage("Eventually");
    });
    const failedId = view.result.current.failure!.messageId;
    expect(view.result.current.undeliveredIds.has(failedId)).toBe(true);

    await act(async () => {
      await view.result.current.retrySend();
    });

    expect(view.result.current.undeliveredIds.has(failedId)).toBe(false);
    expect(view.result.current.undeliveredIds.size).toBe(0);
    expect(view.result.current.messages.map((m) => m.role)).toEqual([
      "user",
      "assistant",
    ]);
  });

  it("does not carry undelivered status across a slug change", async () => {
    mockedBusiness.mockImplementation((slug: string) =>
      Promise.resolve(apiOk({ ...BUSINESS, slug })),
    );
    mockedHistory.mockResolvedValue(apiOk({ messages: [] }));
    mockedSend.mockRejectedValue(new ApiError(500, "boom"));

    const view = renderHook(({ slug }) => useConversation(slug), {
      initialProps: { slug: "one" },
    });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    await act(async () => {
      await view.result.current.sendMessage("lost on one");
    });
    expect(view.result.current.undeliveredIds.size).toBe(1);

    view.rerender({ slug: "two" });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    expect(view.result.current.undeliveredIds.size).toBe(0);
    expect(view.result.current.failure).toBeNull();
    expect(view.result.current.messages).toEqual([]);
  });

  it("ignores a stale failed send when marking undelivered status", async () => {
    mockedBusiness.mockImplementation((slug: string) =>
      Promise.resolve(apiOk({ ...BUSINESS, slug })),
    );
    mockedHistory.mockResolvedValue(apiOk({ messages: [] }));

    const staleSend = deferred<
      Awaited<ReturnType<typeof mockedSend>>
    >();
    mockedSend.mockImplementation((request: { business_slug: string }) =>
      request.business_slug === "one"
        ? staleSend.promise
        : Promise.resolve(apiOk({ response: "two-reply" })),
    );

    const view = renderHook(({ slug }) => useConversation(slug), {
      initialProps: { slug: "one" },
    });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    let oldSend!: Promise<void>;
    await act(async () => {
      oldSend = view.result.current.sendMessage("old message");
      await Promise.resolve();
    });

    view.rerender({ slug: "two" });
    await waitFor(() => expect(view.result.current.phase).toBe("ready"));

    await act(async () => {
      await view.result.current.sendMessage("new message");
    });

    // The stale slug-one request fails late; slug-two state must be untouched.
    await act(async () => {
      staleSend.reject(new ApiError(500, "stale failure"));
      await oldSend;
      await Promise.resolve();
    });

    expect(view.result.current.undeliveredIds.size).toBe(0);
    expect(view.result.current.failure).toBeNull();
    expect(view.result.current.sending).toBe(false);
    expect(view.result.current.messages.map((m) => m.text)).toEqual([
      "new message",
      "two-reply",
    ]);
  });
});

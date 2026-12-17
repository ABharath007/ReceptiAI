import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const API_BASE = "http://api.test";

function jsonResponse(
  body: unknown,
  init: { status?: number; headers?: Record<string, string> } = {},
): Response {
  return new Response(JSON.stringify(body), {
    status: init.status ?? 200,
    headers: { "Content-Type": "application/json", ...init.headers },
  });
}

async function importClient() {
  vi.resetModules();
  process.env.NEXT_PUBLIC_API_BASE_URL = API_BASE;
  return import("./client");
}

describe("api client", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("getConversationHistory returns ordered messages", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        messages: [
          { sender: "user", message: "Hi", sequence_no: 1 },
          { sender: "assistant", message: "Hello", sequence_no: 2 },
        ],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { getConversationHistory } = await importClient();

    const result = await getConversationHistory("clinic-one");

    expect(result.data.messages).toHaveLength(2);
    expect(result.data.messages[1]).toEqual({
      sender: "assistant",
      message: "Hello",
      sequence_no: 2,
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${API_BASE}/chat/history?business_slug=clinic-one`);
    expect(init.method).toBe("GET");
    expect(init.credentials).toBe("include");
  });

  it("getConversationHistory returns an empty message list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ messages: [] })),
    );
    const { getConversationHistory } = await importClient();

    const result = await getConversationHistory("clinic-one");

    expect(result.data).toEqual({ messages: [] });
  });

  it("getConversationHistory URL-encodes the business slug", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ messages: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const { getConversationHistory } = await importClient();

    await getConversationHistory("my shop/clinic");

    expect(fetchMock.mock.calls[0][0]).toBe(
      `${API_BASE}/chat/history?business_slug=my%20shop%2Fclinic`,
    );
  });

  it("surfaces backend errors as ApiError with status and detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          jsonResponse(
            { detail: "Conversation authorization is required." },
            { status: 401 },
          ),
        ),
    );
    const { getConversationHistory, ApiError } = await importClient();

    const error = await getConversationHistory("clinic-one").catch(
      (err: unknown) => err,
    );

    expect(error).toBeInstanceOf(ApiError);
    expect((error as InstanceType<typeof ApiError>).status).toBe(401);
    expect((error as InstanceType<typeof ApiError>).detail).toBe(
      "Conversation authorization is required.",
    );
  });

  it("sendChatMessage forwards the caller Idempotency-Key", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ response: "Hello" }));
    vi.stubGlobal("fetch", fetchMock);
    const { sendChatMessage } = await importClient();

    await sendChatMessage(
      { business_slug: "clinic-one", message: "Hi" },
      "idem-key-123",
    );

    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers["Idempotency-Key"]).toBe("idem-key-123");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(JSON.parse(init.body)).toEqual({
      business_slug: "clinic-one",
      message: "Hi",
    });
  });

  it("captures X-CSRF-Token from a response and forwards it on the next request", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse({ response: "Hello" }, { headers: { "X-CSRF-Token": "tok-1" } }),
      )
      .mockResolvedValueOnce(jsonResponse({ messages: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const { sendChatMessage, getConversationHistory } = await importClient();

    await sendChatMessage(
      { business_slug: "clinic-one", message: "Hi" },
      "k1",
    );
    await getConversationHistory("clinic-one");

    expect(fetchMock.mock.calls[1][1].headers["X-CSRF-Token"]).toBe("tok-1");
  });

  it("retries once after a 403 that issues a fresh CSRF token", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse(
          { detail: "CSRF validation failed." },
          { status: 403, headers: { "X-CSRF-Token": "tok-fresh" } },
        ),
      )
      .mockResolvedValueOnce(jsonResponse({ messages: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const { getConversationHistory } = await importClient();

    const result = await getConversationHistory("clinic-one");

    expect(result.data).toEqual({ messages: [] });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][1].headers["X-CSRF-Token"]).toBe(
      "tok-fresh",
    );
  });

  it("does not retry a 403 without an issued token", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(
          { detail: "Browser origin is not allowed." },
          { status: 403 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);
    const { getConversationHistory, ApiError } = await importClient();

    const error = await getConversationHistory("clinic-one").catch(
      (err: unknown) => err,
    );

    expect(error).toBeInstanceOf(ApiError);
    expect((error as InstanceType<typeof ApiError>).status).toBe(403);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

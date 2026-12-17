import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../lib/api/client";
import {
  getConversationHistory,
  getPublicBusiness,
  sendChatMessage,
} from "../../lib/api/client";
import { generateIdempotencyKey } from "../../lib/utils";
import { ChatPage } from "./ChatPage";

// Only the network boundary is mocked; ChatPage, useConversation and all
// chat components run for real.
vi.mock("../../lib/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/api/client")>();
  return {
    ...actual,
    getPublicBusiness: vi.fn(),
    getConversationHistory: vi.fn(),
    sendChatMessage: vi.fn(),
  };
});

vi.mock("../../lib/utils", () => ({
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

function historyOf(
  messages: Array<{ sender: "user" | "assistant"; message: string }>,
) {
  return apiOk({
    messages: messages.map((m, i) => ({ ...m, sequence_no: i + 1 })),
  });
}

async function renderChat(slug = "clinic-one") {
  render(<ChatPage slug={slug} />);
  await screen.findByLabelText("Type your message");
}

function typeAndSend(text: string) {
  const input = screen.getByLabelText("Type your message");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: "Enter" });
}

describe("ChatPage integration (real hook + components, mocked API)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockedKey.mockReturnValue("idem-key-1");
  });

  it("loads business and restores ordered history, then sends and receives a reply", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(
      historyOf([
        { sender: "user", message: "Hi" },
        { sender: "assistant", message: "Hello! How can I help?" },
      ]),
    );
    mockedSend.mockResolvedValue(apiOk({ response: "Booked for 3pm." }));

    await renderChat();

    expect(screen.getByText("Clinic One")).toBeInTheDocument();
    expect(screen.getByText(/Health/)).toBeInTheDocument();
    expect(screen.getByText("Hi")).toBeInTheDocument();
    expect(screen.getByText("Hello! How can I help?")).toBeInTheDocument();

    await waitFor(() =>
      expect(screen.getByLabelText("Type your message")).toBeEnabled(),
    );
    typeAndSend("Book me tomorrow");

    await screen.findByText("Booked for 3pm.");
    expect(screen.getByText("Book me tomorrow")).toBeInTheDocument();
    expect(mockedSend).toHaveBeenCalledWith(
      { business_slug: "clinic-one", message: "Book me tomorrow" },
      "idem-key-1",
    );
    // Order: history, user send, assistant reply.
    const bubbles = document.querySelectorAll(".rounded-2xl.px-4");
    expect(bubbles).toHaveLength(4);
    expect(bubbles[2]).toHaveTextContent("Book me tomorrow");
    expect(bubbles[3]).toHaveTextContent("Booked for 3pm.");
  });

  it("shows empty state for a new conversation", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(historyOf([]));

    await renderChat();

    expect(screen.getByText("Start the conversation")).toBeInTheDocument();
  });

  it("retries a failed send with the same idempotency key", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(historyOf([]));
    mockedSend
      .mockRejectedValueOnce(new ApiError(500, "server error"))
      .mockResolvedValueOnce(apiOk({ response: "Recovered!" }));

    await renderChat();
    typeAndSend("Please retry me");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Not delivered: server error");

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await screen.findByText("Recovered!");
    expect(mockedSend).toHaveBeenCalledTimes(2);
    expect(mockedSend.mock.calls[0][1]).toBe("idem-key-1");
    expect(mockedSend.mock.calls[1][1]).toBe("idem-key-1");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps a dismissed failure visibly undelivered without retry controls", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(historyOf([]));
    mockedSend.mockRejectedValue(new ApiError(500, "boom"));

    await renderChat();
    typeAndSend("Give up on this");

    await screen.findByRole("alert");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));

    expect(screen.getByText("Not delivered — dismissed")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Dismiss" }),
    ).not.toBeInTheDocument();
    // The undelivered bubble is still marked.
    expect(screen.getByText("Give up on this")).toHaveClass("ring-2");
  });

  it("restores conversation history after a refresh (remount)", async () => {
    mockedBusiness.mockResolvedValue(apiOk(BUSINESS));
    mockedHistory
      .mockResolvedValueOnce(historyOf([]))
      .mockResolvedValueOnce(
        historyOf([
          { sender: "user", message: "Earlier question" },
          { sender: "assistant", message: "Earlier answer" },
        ]),
      );

    const first = render(<ChatPage slug="clinic-one" />);
    await screen.findByText("Start the conversation");
    first.unmount();

    // Simulate page refresh: fresh mount, history now returns prior messages.
    await renderChat();

    expect(screen.getByText("Earlier question")).toBeInTheDocument();
    expect(screen.getByText("Earlier answer")).toBeInTheDocument();
    expect(mockedHistory).toHaveBeenCalledTimes(2);
  });

  it("isolates conversations when the business slug changes", async () => {
    mockedBusiness.mockImplementation((slug: string) =>
      Promise.resolve(
        apiOk({ ...BUSINESS, slug, name: `Biz ${slug}` }),
      ),
    );
    mockedHistory.mockImplementation((slug: string) =>
      Promise.resolve(
        historyOf(
          slug === "one"
            ? [{ sender: "user", message: "one-history" }]
            : [{ sender: "assistant", message: "two-history" }],
        ),
      ),
    );
    mockedSend.mockResolvedValue(apiOk({ response: "ok" }));

    const view = render(<ChatPage slug="one" />);
    await screen.findByText("one-history");
    expect(screen.getByText("Biz one")).toBeInTheDocument();

    view.rerender(<ChatPage slug="two" />);
    await screen.findByText("two-history");

    expect(screen.queryByText("one-history")).not.toBeInTheDocument();
    expect(screen.getByText("Biz two")).toBeInTheDocument();
    expect(mockedBusiness).toHaveBeenCalledWith("two");
    expect(mockedHistory).toHaveBeenCalledWith("two");
  });

  it("shows a recoverable error for an unknown business and creates no conversation", async () => {
    mockedBusiness.mockRejectedValue(new ApiError(404, "Business not found"));

    render(<ChatPage slug="missing" />);

    expect(await screen.findByText("Business not found")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(mockedHistory).not.toHaveBeenCalled();
    expect(mockedSend).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("Type your message")).not.toBeInTheDocument();
  });

  it("shows a recoverable error for an unverified business", async () => {
    mockedBusiness.mockRejectedValue(
      new ApiError(403, "Business is not verified"),
    );

    render(<ChatPage slug="unverified" />);

    expect(
      await screen.findByText("Business is not verified"),
    ).toBeInTheDocument();
    expect(mockedHistory).not.toHaveBeenCalled();
    expect(mockedSend).not.toHaveBeenCalled();
  });

  it("retries initialization after an init failure", async () => {
    mockedBusiness
      .mockRejectedValueOnce(new ApiError(500, "temporary failure"))
      .mockResolvedValueOnce(apiOk(BUSINESS));
    mockedHistory.mockResolvedValue(historyOf([]));

    render(<ChatPage slug="clinic-one" />);
    expect(await screen.findByText("temporary failure")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    await screen.findByLabelText("Type your message");
    expect(screen.getByText("Clinic One")).toBeInTheDocument();
    expect(mockedBusiness).toHaveBeenCalledTimes(2);
  });
});

import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { UseConversationResult } from "../../hooks/useConversation";
import { useConversation } from "../../hooks/useConversation";
import { ChatHeader } from "./ChatHeader";
import { ChatPage } from "./ChatPage";
import { MessageInput } from "./MessageInput";
import { MessageList } from "./MessageList";

vi.mock("../../hooks/useConversation", () => ({
  useConversation: vi.fn(),
}));

const mockedHook = vi.mocked(useConversation);

function hookResult(
  overrides: Partial<UseConversationResult> = {},
): UseConversationResult {
  return {
    business: { slug: "clinic-one", name: "Clinic One", industry: "Health" },
    messages: [],
    phase: "ready",
    initError: null,
    historyWarning: null,
    sending: false,
    failure: null,
    undeliveredIds: new Set<string>(),
    canSend: true,
    sendMessage: vi.fn(),
    retrySend: vi.fn(),
    discardFailure: vi.fn(),
    retryInit: vi.fn(),
    ...overrides,
  };
}

describe("ChatHeader", () => {
  it("renders business name, industry and ReceptiAI identity", () => {
    render(<ChatHeader name="Clinic One" industry="Health" />);
    expect(screen.getByText("Clinic One")).toBeInTheDocument();
    expect(screen.getByText(/Health/)).toBeInTheDocument();
    expect(screen.getByText(/ReceptiAI/)).toBeInTheDocument();
  });
});

describe("MessageList", () => {
  const messages = [
    { id: "m-1", role: "user" as const, text: "Hi" },
    { id: "m-2", role: "assistant" as const, text: "Hello!" },
  ];

  it("renders user and assistant bubbles with correct alignment", () => {
    const { container } = render(
      <MessageList
        messages={messages}
        sending={false}
        failure={null}
        undeliveredIds={new Set()}
        onRetry={vi.fn()}
        onDismissFailure={vi.fn()}
      />,
    );
    const rows = container.querySelectorAll(".flex.justify-end, .flex.justify-start");
    expect(rows).toHaveLength(2);
    expect(rows[0].className).toContain("justify-end");
    expect(rows[1].className).toContain("justify-start");
    expect(screen.getByText("Hi")).toBeInTheDocument();
    expect(screen.getByText("Hello!")).toBeInTheDocument();
  });

  it("shows an empty state when there are no messages", () => {
    render(
      <MessageList
        messages={[]}
        sending={false}
        failure={null}
        undeliveredIds={new Set()}
        onRetry={vi.fn()}
        onDismissFailure={vi.fn()}
      />,
    );
    expect(screen.getByText("Start the conversation")).toBeInTheDocument();
  });

  it("shows a sending indicator while awaiting a reply", () => {
    render(
      <MessageList
        messages={messages}
        sending={true}
        failure={null}
        undeliveredIds={new Set()}
        onRetry={vi.fn()}
        onDismissFailure={vi.fn()}
      />,
    );
    expect(screen.getByTestId("assistant-pending")).toBeInTheDocument();
  });

  it("marks the failed message and exposes retry/dismiss controls", () => {
    const onRetry = vi.fn();
    const onDismiss = vi.fn();
    const failure = {
      messageId: "m-1",
      text: "Hi",
      idempotencyKey: "k",
      detail: "boom",
      retryAfter: "3",
    };
    render(
      <MessageList
        messages={messages}
        sending={false}
        failure={failure}
        undeliveredIds={new Set(["m-1"])}
        onRetry={onRetry}
        onDismissFailure={onDismiss}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Not delivered: boom");
    expect(screen.getByRole("alert")).toHaveTextContent("Try again in 3s");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(onRetry).toHaveBeenCalledOnce();
    expect(onDismiss).toHaveBeenCalledOnce();
  });

  it("shows a dismissed undelivered message without retry controls", () => {
    render(
      <MessageList
        messages={messages}
        sending={false}
        failure={null}
        undeliveredIds={new Set(["m-1"])}
        onRetry={vi.fn()}
        onDismissFailure={vi.fn()}
      />,
    );
    expect(screen.getByText("Not delivered — dismissed")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Dismiss" }),
    ).not.toBeInTheDocument();
    // The assistant message is unaffected.
    expect(
      screen.queryAllByText("Not delivered — dismissed"),
    ).toHaveLength(1);
  });
});

describe("MessageInput", () => {
  it("sends on Enter and ignores Shift+Enter", () => {
    const onSend = vi.fn();
    render(<MessageInput disabled={false} sending={false} onSend={onSend} />);
    const input = screen.getByLabelText("Type your message");

    fireEvent.change(input, { target: { value: "hello" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(onSend).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("hello");
  });

  it("rejects whitespace-only messages", () => {
    const onSend = vi.fn();
    render(<MessageInput disabled={false} sending={false} onSend={onSend} />);
    const input = screen.getByLabelText("Type your message");
    fireEvent.change(input, { target: { value: "   " } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
  });

  it("disables input and button while sending", () => {
    render(<MessageInput disabled={false} sending={true} onSend={vi.fn()} />);
    expect(screen.getByLabelText("Type your message")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Send message" })).toHaveTextContent(
      "Sending…",
    );
  });

  it("disables input before initialization completes", () => {
    render(<MessageInput disabled={true} sending={false} onSend={vi.fn()} />);
    expect(screen.getByLabelText("Type your message")).toBeDisabled();
  });
});

describe("ChatPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows a loading skeleton while initializing", () => {
    mockedHook.mockReturnValue(hookResult({ phase: "loading", business: null }));
    const { container } = render(<ChatPage slug="clinic-one" />);
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows the init error and retries on demand", () => {
    const retryInit = vi.fn();
    mockedHook.mockReturnValue(
      hookResult({ phase: "error", initError: "boom", retryInit }),
    );
    render(<ChatPage slug="clinic-one" />);
    expect(screen.getByText("boom")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(retryInit).toHaveBeenCalledOnce();
  });

  it("renders the ready conversation with header, warning and composer", () => {
    mockedHook.mockReturnValue(
      hookResult({
        historyWarning: "Previous session expired.",
        messages: [{ id: "m-1", role: "user", text: "Hi" }],
      }),
    );
    render(<ChatPage slug="clinic-one" />);
    expect(screen.getByText("Clinic One")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Previous session expired.",
    );
    expect(screen.getByText("Hi")).toBeInTheDocument();
    expect(screen.getByLabelText("Type your message")).toBeInTheDocument();
  });
});

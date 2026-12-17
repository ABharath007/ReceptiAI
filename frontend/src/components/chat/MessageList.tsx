"use client";

import { useEffect, useRef } from "react";

import type { ConversationMessageItem, SendFailure } from "../../hooks/useConversation";

interface MessageListProps {
  messages: ConversationMessageItem[];
  sending: boolean;
  failure: SendFailure | null;
  undeliveredIds: ReadonlySet<string>;
  onRetry: () => void;
  onDismissFailure: () => void;
}

function AssistantPending() {
  return (
    <div className="flex justify-start" data-testid="assistant-pending">
      <div className="rounded-2xl rounded-bl-sm bg-zinc-100 px-4 py-3 dark:bg-zinc-800">
        <span className="flex gap-1" aria-label="Assistant is typing">
          <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-400 [animation-delay:-0.3s]" />
          <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-400 [animation-delay:-0.15s]" />
          <span className="h-2 w-2 animate-bounce rounded-full bg-zinc-400" />
        </span>
      </div>
    </div>
  );
}

export function MessageList({
  messages,
  sending,
  failure,
  undeliveredIds,
  onRetry,
  onDismissFailure,
}: MessageListProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, [messages, sending, failure]);

  if (messages.length === 0 && !sending) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
        <p className="text-sm font-medium text-zinc-700 dark:text-zinc-300">
          Start the conversation
        </p>
        <p className="text-sm text-zinc-500 dark:text-zinc-400">
          Send a message below — the assistant will reply here.
        </p>
      </div>
    );
  }

  return (
    <div className="flex-1 space-y-3 overflow-y-auto px-4 py-4">
      {messages.map((message) => {
        const isUser = message.role === "user";
        const isUndelivered = undeliveredIds.has(message.id);
        const isRetryable = failure?.messageId === message.id;
        return (
          <div
            key={message.id}
            className={`flex ${isUser ? "justify-end" : "justify-start"}`}
          >
            <div className="max-w-[85%] sm:max-w-[75%]">
              <div
                className={`rounded-2xl px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap ${
                  isUser
                    ? "rounded-br-sm bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900"
                    : "rounded-bl-sm bg-zinc-100 text-zinc-900 dark:bg-zinc-800 dark:text-zinc-50"
                } ${isUndelivered ? "ring-2 ring-red-400" : ""}`}
              >
                {message.text}
              </div>
              {isUndelivered && !isRetryable && (
                <p className="mt-1.5 text-xs text-zinc-500 dark:text-zinc-400">
                  Not delivered — dismissed
                </p>
              )}
              {isRetryable && failure && (
                <div
                  className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-red-600 dark:text-red-400"
                  role="alert"
                >
                  <span>Not delivered{failure.detail ? `: ${failure.detail}` : ""}</span>
                  {failure.retryAfter && (
                    <span>Try again in {failure.retryAfter}s</span>
                  )}
                  <button
                    type="button"
                    onClick={onRetry}
                    className="font-medium text-zinc-700 underline underline-offset-2 hover:text-zinc-900 dark:text-zinc-300 dark:hover:text-zinc-100"
                  >
                    Retry
                  </button>
                  <button
                    type="button"
                    onClick={onDismissFailure}
                    className="font-medium text-zinc-500 underline underline-offset-2 hover:text-zinc-700 dark:text-zinc-400 dark:hover:text-zinc-200"
                  >
                    Dismiss
                  </button>
                </div>
              )}
            </div>
          </div>
        );
      })}
      {sending && <AssistantPending />}
      <div ref={bottomRef} />
    </div>
  );
}

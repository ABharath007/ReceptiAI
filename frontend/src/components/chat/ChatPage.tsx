"use client";

import { useConversation } from "../../hooks/useConversation";
import { ChatHeader } from "./ChatHeader";
import { MessageInput } from "./MessageInput";
import { MessageList } from "./MessageList";

interface ChatPageProps {
  slug: string;
}

export function ChatPage({ slug }: ChatPageProps) {
  const {
    business,
    messages,
    phase,
    initError,
    historyWarning,
    sending,
    failure,
    undeliveredIds,
    canSend,
    sendMessage,
    retrySend,
    discardFailure,
    retryInit,
  } = useConversation(slug);

  return (
    <div className="mx-auto flex h-dvh w-full max-w-2xl flex-col bg-zinc-50 dark:bg-zinc-950">
      {phase === "loading" && (
        <div className="flex flex-1 flex-col">
          <div className="border-b border-zinc-200 bg-white px-4 py-3 dark:border-zinc-800 dark:bg-zinc-950">
            <div className="h-10 w-10 animate-pulse rounded-full bg-zinc-200 dark:bg-zinc-800" />
          </div>
          <div className="flex-1 animate-pulse space-y-4 px-4 py-6">
            <div className="h-10 w-2/3 rounded-2xl bg-zinc-200 dark:bg-zinc-800" />
            <div className="ml-auto h-10 w-1/2 rounded-2xl bg-zinc-200 dark:bg-zinc-800" />
            <div className="h-10 w-3/5 rounded-2xl bg-zinc-200 dark:bg-zinc-800" />
          </div>
        </div>
      )}

      {phase === "error" && (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
          <p className="text-sm font-medium text-zinc-800 dark:text-zinc-200">
            {initError ?? "Something went wrong."}
          </p>
          <button
            type="button"
            onClick={retryInit}
            className="rounded-lg bg-zinc-900 px-4 py-2 text-sm font-medium text-white hover:bg-zinc-700 focus:outline-none focus:ring-2 focus:ring-zinc-400 dark:bg-zinc-100 dark:text-zinc-900"
          >
            Try again
          </button>
        </div>
      )}

      {phase === "ready" && business && (
        <>
          <ChatHeader name={business.name} industry={business.industry} />
          {historyWarning && (
            <div
              className="border-b border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200"
              role="status"
            >
              {historyWarning}
            </div>
          )}
          <MessageList
            messages={messages}
            sending={sending}
            failure={failure}
            undeliveredIds={undeliveredIds}
            onRetry={retrySend}
            onDismissFailure={discardFailure}
          />
          <MessageInput
            disabled={!canSend}
            sending={sending}
            onSend={sendMessage}
          />
        </>
      )}
    </div>
  );
}

"use client";

import { useState } from "react";

interface MessageInputProps {
  disabled: boolean;
  sending: boolean;
  onSend: (text: string) => void;
}

export function MessageInput({ disabled, sending, onSend }: MessageInputProps) {
  const [value, setValue] = useState("");

  const handleSend = () => {
    const text = value.trim();
    if (!text || disabled || sending) {
      return;
    }
    onSend(text);
    setValue("");
  };

  return (
    <form
      className="border-t border-zinc-200 bg-white px-4 py-3 dark:border-zinc-800 dark:bg-zinc-950"
      onSubmit={(event) => {
        event.preventDefault();
        handleSend();
      }}
    >
      <div className="flex items-end gap-2">
        <label htmlFor="chat-message" className="sr-only">
          Type your message
        </label>
        <textarea
          id="chat-message"
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              handleSend();
            }
          }}
          rows={1}
          placeholder="Type a message…"
          disabled={disabled || sending}
          className="max-h-32 min-h-[42px] flex-1 resize-none rounded-xl border border-zinc-300 bg-white px-3.5 py-2.5 text-sm text-zinc-900 placeholder:text-zinc-400 focus:border-zinc-500 focus:outline-none focus:ring-2 focus:ring-zinc-300 disabled:cursor-not-allowed disabled:bg-zinc-100 disabled:text-zinc-400 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-50 dark:placeholder:text-zinc-500 dark:focus:border-zinc-500 dark:focus:ring-zinc-700 dark:disabled:bg-zinc-800"
        />
        <button
          type="submit"
          disabled={disabled || sending || !value.trim()}
          aria-label="Send message"
          className="flex h-[42px] shrink-0 items-center justify-center rounded-xl bg-zinc-900 px-4 text-sm font-medium text-white transition-colors hover:bg-zinc-700 focus:outline-none focus:ring-2 focus:ring-zinc-400 focus:ring-offset-2 disabled:cursor-not-allowed disabled:bg-zinc-300 disabled:text-zinc-500 dark:bg-zinc-100 dark:text-zinc-900 dark:hover:bg-zinc-300 dark:focus:ring-zinc-500 dark:disabled:bg-zinc-700 dark:disabled:text-zinc-400"
        >
          {sending ? "Sending…" : "Send"}
        </button>
      </div>
    </form>
  );
}

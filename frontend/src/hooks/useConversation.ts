"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import {
  ApiError,
  getConversationHistory,
  getPublicBusiness,
  sendChatMessage,
} from "../lib/api/client";
import type {
  ConversationHistoryResponse,
  PublicBusinessResponse,
} from "../lib/api/types";
import { generateIdempotencyKey } from "../lib/utils";

export type ConversationPhase = "loading" | "ready" | "error";

export interface ConversationMessageItem {
  id: string;
  role: "user" | "assistant";
  text: string;
}

export interface SendFailure {
  messageId: string;
  text: string;
  idempotencyKey: string;
  detail: string;
  retryAfter: string | null;
}

export interface UseConversationResult {
  business: PublicBusinessResponse | null;
  messages: ConversationMessageItem[];
  phase: ConversationPhase;
  initError: string | null;
  historyWarning: string | null;
  sending: boolean;
  failure: SendFailure | null;
  undeliveredIds: ReadonlySet<string>;
  canSend: boolean;
  sendMessage: (text: string) => Promise<void>;
  retrySend: () => Promise<void>;
  discardFailure: () => void;
  retryInit: () => void;
}

let messageIdCounter = 0;
function nextMessageId(): string {
  messageIdCounter += 1;
  return `m-${messageIdCounter}`;
}

function historyToMessages(
  history: ConversationHistoryResponse,
): ConversationMessageItem[] {
  return history.messages.map((message) => ({
    id: `seq-${message.sequence_no}`,
    role: message.sender,
    text: message.message,
  }));
}

export function useConversation(slug: string): UseConversationResult {
  const [business, setBusiness] = useState<PublicBusinessResponse | null>(null);
  const [messages, setMessages] = useState<ConversationMessageItem[]>([]);
  const [phase, setPhase] = useState<ConversationPhase>("loading");
  const [initError, setInitError] = useState<string | null>(null);
  const [historyWarning, setHistoryWarning] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [failure, setFailure] = useState<SendFailure | null>(null);
  const [undeliveredIds, setUndeliveredIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [initNonce, setInitNonce] = useState(0);

  const sendingRef = useRef(false);
  const slugRef = useRef(slug);

  useEffect(() => {
    let cancelled = false;
    slugRef.current = slug;
    const requestSlug = slug;
    (async () => {
      setBusiness(null);
      setMessages([]);
      setPhase("loading");
      setInitError(null);
      setHistoryWarning(null);
      setFailure(null);
      setUndeliveredIds(new Set());
      setSending(false);
      sendingRef.current = false;

      try {
        const businessResult = await getPublicBusiness(requestSlug);
        if (cancelled) return;
        setBusiness(businessResult.data);

        try {
          const historyResult = await getConversationHistory(requestSlug);
          if (cancelled) return;
          setMessages(historyToMessages(historyResult.data));
        } catch (historyError) {
          if (cancelled) return;
          if (historyError instanceof ApiError) {
            if (historyError.status === 401) {
              // Genuine new visitor: no session exists yet.
              setMessages([]);
            } else if (historyError.status === 404) {
              // Stale/invalid session credential: surfaced, not silent.
              setMessages([]);
              setHistoryWarning(
                "Your previous conversation session is no longer available. You can start a new message below.",
              );
            } else {
              setPhase("error");
              setInitError(historyError.detail);
              return;
            }
          } else {
            setPhase("error");
            setInitError("Conversation history could not be loaded.");
            return;
          }
        }
        if (!cancelled) {
          setPhase("ready");
        }
      } catch (businessError) {
        if (cancelled) return;
        setPhase("error");
        setInitError(
          businessError instanceof ApiError
            ? businessError.detail
            : "Business information could not be loaded.",
        );
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [slug, initNonce]);

  const deliver = useCallback(
    async (text: string, idempotencyKey: string, messageId: string) => {
      const requestSlug = slugRef.current;
      try {
        const result = await sendChatMessage(
          { business_slug: requestSlug, message: text },
          idempotencyKey,
        );
        if (slugRef.current !== requestSlug) {
          return;
        }
        setUndeliveredIds((current) => {
          if (!current.has(messageId)) {
            return current;
          }
          const next = new Set(current);
          next.delete(messageId);
          return next;
        });
        setMessages((current) => [
          ...current,
          { id: nextMessageId(), role: "assistant", text: result.data.response },
        ]);
        setFailure(null);
      } catch (error) {
        if (slugRef.current !== requestSlug) {
          return;
        }
        const detail =
          error instanceof ApiError
            ? error.detail
            : "Message could not be sent. Please try again.";
        const retryAfter =
          error instanceof ApiError ? error.retryAfter : null;
        setUndeliveredIds((current) => new Set(current).add(messageId));
        setFailure({
          messageId,
          text,
          idempotencyKey,
          detail,
          retryAfter,
        });
      } finally {
        if (slugRef.current === requestSlug) {
          sendingRef.current = false;
          setSending(false);
        }
      }
    },
    [],
  );

  const sendMessage = useCallback(
    async (rawText: string) => {
      const text = rawText.trim();
      if (!text || sendingRef.current || phase !== "ready") {
        return;
      }
      sendingRef.current = true;
      setSending(true);
      setFailure(null);
      const idempotencyKey = generateIdempotencyKey();
      const messageId = nextMessageId();
      setMessages((current) => [
        ...current,
        { id: messageId, role: "user", text },
      ]);
      await deliver(text, idempotencyKey, messageId);
    },
    [deliver, phase],
  );

  const retrySend = useCallback(async () => {
    if (sendingRef.current || failure === null) {
      return;
    }
    sendingRef.current = true;
    setSending(true);
    await deliver(failure.text, failure.idempotencyKey, failure.messageId);
  }, [deliver, failure]);

  const discardFailure = useCallback(() => {
    setFailure(null);
  }, []);

  const retryInit = useCallback(() => {
    setInitNonce((nonce) => nonce + 1);
  }, []);

  const canSend = phase === "ready" && !sending && business !== null;

  return {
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
  };
}

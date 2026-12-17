/**
 * Types mirroring verified backend contracts only.
 * Sources: app/schemas/chat.py, app/schemas/business.py (PublicBusinessResponse).
 */

export interface ChatRequest {
  business_slug: string;
  message: string;
}

export interface ChatResponse {
  response: string;
}

export interface PublicBusinessResponse {
  slug: string;
  name: string;
  industry: string;
}

export interface ConversationHistoryMessage {
  sender: "user" | "assistant";
  message: string;
  sequence_no: number;
}

export interface ConversationHistoryResponse {
  messages: ConversationHistoryMessage[];
}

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

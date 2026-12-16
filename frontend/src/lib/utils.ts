/** Generate a unique idempotency key for one user-submitted message. */
export function generateIdempotencyKey(): string {
  return crypto.randomUUID();
}

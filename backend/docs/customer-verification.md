# Customer verification boundary

Customer identity is established only by consuming an OTP challenge bound to a business, channel, phone hash, and active conversation session. The raw OTP, raw session credential, and phone number are not stored in the challenge table. `OTP_HASH_SECRET` must be configured with at least 32 bytes of random secret material; without it, challenge operations fail closed.

The legacy local-code flow still has no real SMS or other delivery provider. Its `/otp` request endpoint therefore fails closed unless a delivery adapter is supplied, and the local `/verify` contract remains code-based. `MockOtpDelivery` exists only for automated tests and must not be configured in production.

Optional settings are `OTP_TTL_SECONDS` (default 300, accepted range 60–600), `OTP_MAX_ATTEMPTS` (default 5), `OTP_RESEND_COOLDOWN_SECONDS` (default 60), and `OTP_MAX_SENDS_PER_HOUR` (default 5). Send quota reservations are stored by business, channel, and keyed phone hash, then row-locked during reservation so parallel sessions cannot bypass the limit. Challenge issuance does not query customers, so its outcome does not reveal whether a phone is registered.

The verification endpoints require the web conversation bearer credential in the `Authorization: Bearer …` header. They do not accept a session ID, customer ID, or caller-supplied verification flag. The current chat endpoint does not issue or resume public conversation credentials, so these endpoints become usable by the chat client when the separately approved conversation lifecycle is implemented.

Migration `20261208_04_customer_verification` adds nullable verified identity fields, the challenge table, and a unique business/phone index. Before changing schema, it stops if exact duplicate `(business_id, phone)` rows exist. The migration does not merge records or normalize existing phone strings; operators must resolve any reported duplicates explicitly. Test migrations only against isolated databases; do not apply this migration to a development database without a reviewed backup and migration plan.

## MSG91 Widget verification transactions

The Widget flow is separate from the local-code challenge flow. `POST /widget/request` validates the authorized conversation session and requested phone, reserves the backend transaction-start quota, replaces any previous pending Widget transaction for that session, and returns an opaque transaction ID and local expiry. The browser then communicates directly with MSG91 Widget. `POST /widget/verify` accepts the transaction ID and Widget access token; the backend verifies the token with MSG91 and binds the session only after the returned phone matches the transaction's keyed phone digest.

The Widget transaction table stores only a digest of the transaction ID and the keyed phone digest. It does not store an OTP, MSG91 access token, AuthKey, or plaintext phone. Transactions transition from `pending` to `verifying` and then to a terminal state (`consumed`, `failed`, `expired`, or `superseded`). A claimed transaction is never reopened. If a provider timeout or process interruption leaves it `verifying`, the expiry check makes it unusable; the customer must start a new Widget flow.

The session phone binding is protected by a conditional database update that succeeds only if the session is still active/unexpired and is either unverified or already bound to the same phone digest. This prevents concurrent transactions from replacing one another's verified phone. A partial unique index allows at most one pending transaction per session.

Backend quotas limit requests that create local Widget transactions. Because the browser communicates directly with MSG91, these quotas do not meter every Widget SMS send or retry. At the default settings, the backend limits transaction starts to one per phone every 60 seconds and five per phone per hour; deployments that change `OTP_RESEND_COOLDOWN_SECONDS` or `OTP_MAX_SENDS_PER_HOUR` should align any provider-side policy accordingly.

With the current defaults, the required provider policy is at least 60 seconds between sends/retries to one phone and no more than five sends/retries to one phone per hour (or stricter). These are application policy values, not verified MSG91 dashboard settings.

MSG91's public [OTP Widget API reference](https://docs.msg91.com/otp-widget) documents retry operations but does not specify resend cooldown or per-phone quota controls. Do not assume those controls exist or are enabled for an account. Before production, confirm with MSG91 which Widget/account-level controls can enforce the required policy, and have MSG91 confirm the exact setting names and configured values. If the provider cannot enforce a suitable policy, backend enforcement for each send/retry requires server-mediated send/resend calls.

The repository currently has no frontend files, so the browser Widget integration remains to be implemented. It must use the conversation bearer credential for both backend endpoints and treat Widget success as provisional until `/widget/verify` succeeds.

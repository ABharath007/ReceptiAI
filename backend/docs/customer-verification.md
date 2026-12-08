# Customer verification boundary

Customer identity is established only by consuming an OTP challenge bound to a business, channel, phone hash, and active conversation session. The raw OTP, raw session credential, and phone number are not stored in the challenge table. `OTP_HASH_SECRET` must be configured with at least 32 bytes of random secret material; without it, challenge operations fail closed.

The current backend has no real SMS or other OTP delivery provider. The public request endpoint therefore returns a clear service-unavailable response, and verified customer operations remain unavailable until a real provider adapter is configured. `MockOtpDelivery` exists only for automated tests and must not be configured in production.

Optional settings are `OTP_TTL_SECONDS` (default 300, accepted range 60–600), `OTP_MAX_ATTEMPTS` (default 5), `OTP_RESEND_COOLDOWN_SECONDS` (default 60), and `OTP_MAX_SENDS_PER_HOUR` (default 5). Send quota reservations are stored by business, channel, and keyed phone hash, then row-locked during reservation so parallel sessions cannot bypass the limit. Challenge issuance does not query customers, so its outcome does not reveal whether a phone is registered.

The verification endpoints require the web conversation bearer credential in the `Authorization: Bearer …` header. They do not accept a session ID, customer ID, or caller-supplied verification flag. The current chat endpoint does not issue or resume public conversation credentials, so these endpoints become usable by the chat client when the separately approved conversation lifecycle is implemented.

Migration `20261208_04_customer_verification` adds nullable verified identity fields, the challenge table, and a unique business/phone index. Before changing schema, it stops if exact duplicate `(business_id, phone)` rows exist. The migration does not merge records or normalize existing phone strings; operators must resolve any reported duplicates explicitly. Test migrations only against isolated databases; do not apply this migration to a development database without a reviewed backup and migration plan.

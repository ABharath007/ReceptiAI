# Conversation operation recovery

Tool mutations that may have an uncertain outcome are never automatically
executed again. The conversation turn remains blocked until its outcome is
resolved.

## Lease and transaction semantics

A managed tool transaction locks the session row and then the turn row, validates
the current fencing token and lease using database time, and holds both locks
through its business mutation, operation update, and result-event write. Claimers
and heartbeats use the same lock order, so they cannot assign a newer fencing
token while that transaction is open.

PostgreSQL also runs a deferred constraint trigger at the commit boundary. It
re-locks those rows in the same order and checks the current token, active
session, and lease against database time. If that check finds expired ownership,
the complete transaction is rejected and rolled back. The locks remain held
until commit or rollback; a waiting claimant can only proceed afterward. This
defines exclusive ownership through the transaction and does not promise that
the lease timestamp is rechecked at the physical instant storage makes the
commit durable.

On recovery, the service reconciles only operations with a durable result
reference for a supported business record (`appointment`, `ticket`, or
`customer`). It verifies that the referenced record exists under the operation's
business before marking the operation successful and appending its result event.
An absent record, unsupported tool, missing reference, or missing call identity
does not prove failure or success; the operation remains `uncertain`.

An unresolved operation marks the turn `execution_outcome_unknown`. The API
returns HTTP 409 for retries, and a different idempotency key cannot bypass the
block. Operators must not replay the tool or manually mark the operation
successful. Escalate it for tenant-scoped review of authoritative business
records. If the evidence remains ambiguous, resolve the customer-facing
business situation outside automatic conversation execution and keep the turn
blocked until an application-reviewed ledger/event repair is available.

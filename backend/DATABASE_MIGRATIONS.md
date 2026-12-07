# Database setup and migrations

The application uses Alembic for schema changes. `Base.metadata.create_all()` remains useful for a new local database, but does not update existing tables.

## Public conversation interim restriction

Public `/chat` does not accept or return an integer conversation session ID. Existing session rows, IDs, and their internal database relationships are preserved, but public visitors cannot resume them until a separate high-entropy conversation credential is designed and added in the conversation-lifecycle phase. Do not send `session_id` from a public client; the API rejects it.

## Upgrade an existing database

1. Back up the database.
2. Ensure `DATABASE_URL` points to the intended database and that the existing `businesses` table is present.
3. From `backend`, run `alembic upgrade head`.

The first migration adds a stable slug to each existing business using a normalized name and the existing business ID as a suffix. It also creates the user and business-membership tables. No user-to-business memberships are guessed from contact emails.

The next migration adds nullable `public_slug`. Existing businesses already marked `VERIFIED` keep their existing slug as their public slug. Pending businesses retain their slug only as a provisional internal identifier; they do not reserve a public slug. Multiple businesses may have `public_slug = NULL`, while non-null public slugs are unique.

Only a trusted database operator may verify a business and assign its public slug. Independently confirm the business identity before running:

```powershell
python -m app.cli.verify_business --business-id 1 --slug north-shore-clinic
```

If `--slug` is omitted, the provisional slug is proposed as the public slug. The operation fails if another verified business already owns that public slug. There is no public API for claiming or verifying an existing business identity.

After a user registers, link that user to an existing business using the database-operator command:

```powershell
python -m app.cli.add_business_member --business-id 1 --email admin@example.com
```

Memberships have no roles: every active member currently has the same administrative permissions for that business, including deletion. Business creation creates a membership only for the authenticated user who created that new business. Public registration cannot join an existing business; adding any other member requires the trusted operator command above.

Registration and login do not currently have application-level rate limiting. Before public launch, enforce limits at a trusted API gateway or add a shared, multi-instance rate-limit store; an in-process counter would not protect a multi-worker deployment.

## Initialize a new local database

```powershell
python -m app.database.init_db
alembic upgrade head
```

`init_db` creates the current metadata for a new empty database. Alembic then records the schema revision. Future schema changes should be migrations; do not rely on `create_all()` to alter deployed tables.

For an existing installation, apply the migrations before deploying code that expects `public_slug`. MySQL may commit DDL statements independently; back up the database and rehearse the upgrade on a copy first.

## SQLAlchemy URLs

For MySQL, use `mysql+pymysql://...`. For PostgreSQL, use `postgresql+psycopg2://...`. URL-encode reserved characters in usernames and passwords.

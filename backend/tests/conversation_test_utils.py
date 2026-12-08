from datetime import timezone


def as_utc(value):
    """Normalize ORM timestamps for assertions across SQLite and PostgreSQL.

    ConversationService writes UTC instants. SQLite's DateTime type drops the
    timezone marker, so naive values from SQLite are interpreted as UTC. Aware
    values (such as PostgreSQL timestamptz values returned in the server's
    session timezone) are converted, preserving the represented instant.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)

"""Validate tool-operation ownership at transaction commit.

Revision ID: 20261211_09
Revises: 20261211_08
"""

from alembic import op


revision = "20261211_09"
down_revision = "20261211_08"
branch_labels = None
depends_on = None


_CREATE_COMMIT_FENCE_FUNCTION = """
CREATE OR REPLACE FUNCTION enforce_conversation_tool_operation_commit_fence()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    checked_at timestamptz;
    ownership_valid boolean;
BEGIN
    IF NEW.status <> 'succeeded' THEN
        RETURN NEW;
    END IF;

    PERFORM 1
    FROM conversation_sessions AS s
    WHERE s.id = NEW.session_id
      AND s.business_id = NEW.business_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Conversation session ownership is no longer valid.'
            USING ERRCODE = '40001';
    END IF;

    PERFORM 1
    FROM conversation_turns AS t
    WHERE t.id = NEW.turn_id
      AND t.session_id = NEW.session_id
      AND t.business_id = NEW.business_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Conversation turn ownership is no longer valid.'
            USING ERRCODE = '40001';
    END IF;

    checked_at := clock_timestamp();
    SELECT EXISTS (
        SELECT 1
        FROM conversation_sessions AS s
        JOIN conversation_turns AS t
          ON t.id = NEW.turn_id
         AND t.session_id = s.id
         AND t.business_id = s.business_id
        WHERE s.id = NEW.session_id
          AND s.business_id = NEW.business_id
          AND s.status = 'active'
          AND s.expires_at > checked_at
          AND t.status = 'running'
          AND t.fencing_token = NEW.claim_fencing_token
          AND t.lease_expires_at > checked_at
    )
    INTO ownership_valid;

    IF NOT ownership_valid THEN
        RAISE EXCEPTION 'Conversation turn lease or fencing token is no longer valid.'
            USING ERRCODE = '40001';
    END IF;
    RETURN NEW;
END;
$function$;
"""

_CREATE_COMMIT_FENCE_TRIGGER = """
CREATE CONSTRAINT TRIGGER ck_conversation_tool_operations_commit_fence
AFTER INSERT OR UPDATE ON conversation_tool_operations
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION enforce_conversation_tool_operation_commit_fence();
"""


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(_CREATE_COMMIT_FENCE_FUNCTION)
        op.execute(_CREATE_COMMIT_FENCE_TRIGGER)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS "
            "ck_conversation_tool_operations_commit_fence "
            "ON conversation_tool_operations"
        )
        op.execute(
            "DROP FUNCTION IF EXISTS "
            "enforce_conversation_tool_operation_commit_fence()"
        )

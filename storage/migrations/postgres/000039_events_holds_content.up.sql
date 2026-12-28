-- Whether the event still has captured content anywhere: in
-- event_content, or inline in its payload (a sub-agent message, an MCP
-- resource body, an error's text, a permission signal's tool input).
-- The worker writes true or false when it inserts an event. NULL means
-- that nobody has looked, which is every row from before this column and
-- every row of a writer that leaves it out; such a row counts as one
-- that may hold content. Nullable with no default, so adding it rewrites
-- nothing.
ALTER TABLE events ADD COLUMN holds_content BOOLEAN;

-- The time before which no stored data may be removed for its age. One
-- row. On a database that already holds an event it is seven days ahead,
-- so that whoever runs it has time to learn of the removal and to turn it
-- off; on an empty one there is nothing to wait for. In the database, so
-- that it survives restarts and is the same for every pod.
CREATE TABLE retention_state (
    singleton         BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    removal_starts_at TIMESTAMPTZ NOT NULL
);
INSERT INTO retention_state (removal_starts_at)
SELECT CASE WHEN EXISTS (SELECT 1 FROM events) THEN NOW() + INTERVAL '7 days' ELSE NOW() END;

-- The events that may hold captured content, oldest first: what removing
-- old content reads. A row leaves the index when its holds_content
-- becomes false, so the index holds the events of the content window and
-- no others once older content is gone. has_content is in it so that
-- counting the events due, and those with an event_content row, reads the
-- index alone. A query uses it only when it writes the condition as here.
--
-- CONCURRENTLY, so building it does not block the workers of a running
-- replica. It cannot run in a transaction, so this file holds this one
-- statement.
CREATE INDEX CONCURRENTLY IF NOT EXISTS events_held_content_idx
    ON events (occurred_at, has_content)
    WHERE holds_content IS NOT FALSE;

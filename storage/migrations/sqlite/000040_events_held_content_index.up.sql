-- SQLite translation of postgres/000040_events_held_content_index.up.sql:
-- the events that may hold captured content, oldest first. A query uses
-- it only when it writes the condition as here.
CREATE INDEX events_held_content_idx
    ON events (occurred_at, has_content)
    WHERE holds_content IS NOT FALSE;

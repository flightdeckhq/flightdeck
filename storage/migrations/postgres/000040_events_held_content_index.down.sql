-- Inverse of 000040: drop the index, without blocking writes to events.
-- One statement: CONCURRENTLY cannot run in a transaction.
DROP INDEX CONCURRENTLY IF EXISTS events_held_content_idx;

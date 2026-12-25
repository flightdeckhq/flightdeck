-- Inverse of 000039: drop the removal date and events.holds_content.
DROP TABLE retention_state;
ALTER TABLE events DROP COLUMN holds_content;

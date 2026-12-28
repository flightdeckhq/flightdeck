-- SQLite translation of postgres/000039_events_holds_content.up.sql
-- (rules in 000001_baseline.up.sql): whether an event still has captured
-- content anywhere, NULL when nobody has looked, and the one-row table
-- with the time before which no stored data may be removed for its age,
-- seven days ahead on a database that already holds an event. See the
-- Postgres file for the reasons.
ALTER TABLE events ADD COLUMN holds_content BOOLEAN;

CREATE TABLE retention_state (
    singleton         BOOLEAN NOT NULL PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    removal_starts_at TIMESTAMP NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', removal_starts_at) IS removal_starts_at)
);
INSERT INTO retention_state (removal_starts_at)
SELECT CASE WHEN EXISTS (SELECT 1 FROM events)
            THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+7 days')
            ELSE strftime('%Y-%m-%dT%H:%M:%fZ', 'now') END;

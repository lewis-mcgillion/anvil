BEGIN;

ALTER TABLE runs ADD COLUMN capture_bytes bigint NOT NULL DEFAULT 0
    CHECK (capture_bytes >= 0);

UPDATE runs SET capture_bytes =
    COALESCE((SELECT sum(octet_length(events.payload::text)) FROM events
              WHERE events.project_id = runs.project_id AND events.run_id = runs.id), 0)
  + COALESCE((SELECT sum(artifacts.size_bytes) FROM artifacts
              WHERE artifacts.project_id = runs.project_id AND artifacts.run_id = runs.id), 0)
WHERE capture_status = 'open';

CREATE INDEX runs_open_capture_bytes ON runs (project_id) INCLUDE (capture_bytes)
    WHERE capture_status = 'open';

INSERT INTO schema_migrations (version) VALUES ('0011_capture_quota');

COMMIT;

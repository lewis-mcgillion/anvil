INSERT INTO organizations (id, slug, name)
VALUES ('0199b167-0000-7000-8000-000000000001', 'tenant-test', 'Tenant test');
INSERT INTO projects (id, organization_id, slug, name)
VALUES
    ('0199b167-0000-7000-8000-000000000011', '0199b167-0000-7000-8000-000000000001', 'one', 'One'),
    ('0199b167-0000-7000-8000-000000000012', '0199b167-0000-7000-8000-000000000001', 'two', 'Two');
INSERT INTO runs (id, project_id)
VALUES
    ('0199b167-0000-7000-8000-000000000021', '0199b167-0000-7000-8000-000000000011'),
    ('0199b167-0000-7000-8000-000000000022', '0199b167-0000-7000-8000-000000000012');

SET ROLE anvil_runtime;
DO $$ BEGIN
    IF (SELECT count(*) FROM runs) <> 0 THEN
        RAISE EXCEPTION 'unscoped read exposed runs';
    END IF;
    IF (SELECT count(*) FROM projects) <> 0 THEN
        RAISE EXCEPTION 'unscoped read exposed projects';
    END IF;
END $$;

-- An unscoped UPDATE must not rewrite any tenant's project.
DO $$
DECLARE changed integer;
BEGIN
    UPDATE projects SET retention_days = 1, name = 'pwned';
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 0 THEN
        RAISE EXCEPTION 'unscoped update rewrote % projects', changed;
    END IF;
END $$;

-- A scoped UPDATE changes exactly the scoped project; rolled back to keep the fixture.
BEGIN;
SELECT set_config('anvil.project_id', '0199b167-0000-7000-8000-000000000011', true);
DO $$
DECLARE changed integer;
BEGIN
    IF (SELECT count(*) FROM projects) <> 1 THEN
        RAISE EXCEPTION 'project-scoped read exposed another project';
    END IF;
    UPDATE projects SET retention_days = 2;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 1 THEN
        RAISE EXCEPTION 'project-scoped update changed % projects', changed;
    END IF;
END $$;
ROLLBACK;

BEGIN;
SELECT set_config('anvil.project_id', '0199b167-0000-7000-8000-000000000011', true);
DO $$ BEGIN
    IF (SELECT count(*) FROM runs) <> 1 THEN
        RAISE EXCEPTION 'project-scoped read exposed another tenant';
    END IF;
END $$;
COMMIT;

DO $$ BEGIN
    IF (SELECT count(*) FROM runs) <> 0 THEN
        RAISE EXCEPTION 'project setting leaked beyond the transaction';
    END IF;
END $$;
RESET ROLE;

-- collection_registry schema — durable processing-state store for Dagster/CaskFS
-- pipeline work: which collections/items argonath is tracking (including
-- each collection's source registration: source_type, workflow tags, status),
-- their external identifiers, a work queue sensors poll/claim from, and
-- per-job results (consumed by sensors deciding what needs to run, collection
-- partition creation in Dagster, and general reporting in Superset).
--
-- Visibility is not tracked here — dc-showcase's dcf_edits.collection_edit
-- owns it.
--
-- A job_queue row is a claim ticket: a sensor deletes the row when it picks
-- up the work, and from that point the in-flight state lives in Dagster's
-- own run tracking until a job_result row is written back (via
-- upsert_job_result below) — there is no "status" column here by design.

CREATE SCHEMA IF NOT EXISTS collection_registry;

-- ---------------------------------------------------------------------------
-- collection / item
-- ---------------------------------------------------------------------------

-- name is the collection key, "bronze/[group]/[slug]". source_type 'unknown'
-- marks a collection collection_registry saw (e.g. a hand-run `digtk state`
-- command) but nothing registered; registration lookups skip those rows.
CREATE TABLE IF NOT EXISTS collection_registry.collection (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name             TEXT NOT NULL UNIQUE,
    group_name       TEXT GENERATED ALWAYS AS (split_part(name, '/', 2)) STORED,
    slug             TEXT GENERATED ALWAYS AS (split_part(name, '/', 3)) STORED,
    source_type      TEXT NOT NULL DEFAULT 'unknown'
                     CHECK (source_type IN ('manual', 'preservica', 'unknown')),
    workflow_tags    TEXT[] NOT NULL DEFAULT '{}',  -- from the 'argonath' identifier, e.g. {sync,ai}
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    last_synced_at   TIMESTAMPTZ,
    last_updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS collection_registry.item (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name             TEXT NOT NULL UNIQUE,
    last_updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- identifiers — multiple external identifiers per collection/item
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_registry.collection_identifiers (
    id            SERIAL PRIMARY KEY,
    collection_id UUID NOT NULL REFERENCES collection_registry.collection(id) ON DELETE CASCADE,
    id_type       TEXT NOT NULL,
    id_value      TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (collection_id, id_type, id_value)
);

CREATE INDEX IF NOT EXISTS collection_identifiers_lookup_idx
    ON collection_registry.collection_identifiers (id_type, id_value);

-- A slug must be unique among active registered collections; a disabled one
-- frees its slug. No auto-disambiguation — see
-- digtk.models.collection.register_collection().
CREATE UNIQUE INDEX IF NOT EXISTS collection_active_slug_uq
    ON collection_registry.collection (slug)
    WHERE status = 'active' AND source_type <> 'unknown';

CREATE TABLE IF NOT EXISTS collection_registry.item_identifiers (
    id         SERIAL PRIMARY KEY,
    item_id    UUID NOT NULL REFERENCES collection_registry.item(id) ON DELETE CASCADE,
    id_type    TEXT NOT NULL,
    id_value   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (item_id, id_type, id_value)
);

CREATE INDEX IF NOT EXISTS item_identifiers_lookup_idx
    ON collection_registry.item_identifiers (id_type, id_value);

-- ---------------------------------------------------------------------------
-- collection_item — relates table; an item can belong to multiple
-- collections. Cascades on delete of either side.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_registry.collection_item (
    id            SERIAL PRIMARY KEY,
    collection_id UUID NOT NULL REFERENCES collection_registry.collection(id) ON DELETE CASCADE,
    item_id       UUID NOT NULL REFERENCES collection_registry.item(id) ON DELETE CASCADE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (collection_id, item_id)
);

CREATE INDEX IF NOT EXISTS collection_item_item_idx
    ON collection_registry.collection_item (item_id);

-- ---------------------------------------------------------------------------
-- job_queue — pending work. A sensor claims a row by deleting it; no status
-- column (see header comment).
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_registry.job_queue (
    id            SERIAL PRIMARY KEY,
    collection_id UUID REFERENCES collection_registry.collection(id) ON DELETE CASCADE,
    item_id       UUID REFERENCES collection_registry.item(id) ON DELETE CASCADE,
    job_name      TEXT NOT NULL,
    config        JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (num_nonnulls(collection_id, item_id) = 1)
);

CREATE INDEX IF NOT EXISTS job_queue_poll_idx
    ON collection_registry.job_queue (job_name, collection_id, item_id);

-- ---------------------------------------------------------------------------
-- job_result — exactly one row per (job_name, collection) or
-- (job_name, item), kept current via upsert_job_result(). Read by sensors
-- deciding what needs to run, Dagster partition creation, and Superset.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_registry.job_result (
    id            SERIAL PRIMARY KEY,
    collection_id UUID REFERENCES collection_registry.collection(id) ON DELETE CASCADE,
    item_id       UUID REFERENCES collection_registry.item(id) ON DELETE CASCADE,
    job_name      TEXT NOT NULL,
    result        JSONB,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (num_nonnulls(collection_id, item_id) = 1)
);

-- Two partial unique indexes rather than one plain UNIQUE(job_name,
-- collection_id, item_id): NULLs don't conflict under a plain multi-column
-- UNIQUE constraint, so that alone wouldn't stop duplicate rows for the same
-- (job_name, collection_id) pair when item_id is NULL on both.
CREATE UNIQUE INDEX IF NOT EXISTS job_result_collection_uq
    ON collection_registry.job_result (job_name, collection_id) WHERE item_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS job_result_item_uq
    ON collection_registry.job_result (job_name, item_id) WHERE collection_id IS NULL;

-- Upsert so there is ever only one job_result row per (job_name, target).
-- Picks whichever partial unique index above applies based on which of
-- p_collection_id / p_item_id is set.
CREATE OR REPLACE FUNCTION collection_registry.upsert_job_result(
    p_job_name TEXT,
    p_collection_id UUID,
    p_item_id UUID,
    p_result JSONB
) RETURNS collection_registry.job_result AS $$
DECLARE
    v_row collection_registry.job_result;
BEGIN
    IF num_nonnulls(p_collection_id, p_item_id) != 1 THEN
        RAISE EXCEPTION 'upsert_job_result: exactly one of p_collection_id / p_item_id must be set';
    END IF;

    IF p_collection_id IS NOT NULL THEN
        INSERT INTO collection_registry.job_result (job_name, collection_id, item_id, result, updated_at)
        VALUES (p_job_name, p_collection_id, NULL, p_result, now())
        ON CONFLICT (job_name, collection_id) WHERE item_id IS NULL
        DO UPDATE SET result = EXCLUDED.result, updated_at = now()
        RETURNING * INTO v_row;
    ELSE
        INSERT INTO collection_registry.job_result (job_name, collection_id, item_id, result, updated_at)
        VALUES (p_job_name, NULL, p_item_id, p_result, now())
        ON CONFLICT (job_name, item_id) WHERE collection_id IS NULL
        DO UPDATE SET result = EXCLUDED.result, updated_at = now()
        RETURNING * INTO v_row;
    END IF;

    RETURN v_row;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- Lookup indexes by target. The poll/unique indexes above all lead with
-- job_name, so they can't serve joins, FK cascades (ON DELETE CASCADE from
-- item/collection) or rollups_due()'s queue check by item_id/collection_id.
-- The time and status indexes back Superset time-range filters and
-- single-number panels (queue age, failed/succeeded counts).
-- ---------------------------------------------------------------------------

CREATE INDEX IF NOT EXISTS job_queue_item_idx
    ON collection_registry.job_queue (item_id) WHERE item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS job_queue_collection_idx
    ON collection_registry.job_queue (collection_id) WHERE collection_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS job_queue_created_at_idx
    ON collection_registry.job_queue (created_at);

CREATE INDEX IF NOT EXISTS job_result_item_idx
    ON collection_registry.job_result (item_id) WHERE item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS job_result_collection_idx
    ON collection_registry.job_result (collection_id) WHERE collection_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS job_result_updated_at_idx
    ON collection_registry.job_result (updated_at);

CREATE INDEX IF NOT EXISTS job_result_status_idx
    ON collection_registry.job_result (job_name, (result->>'status'));

-- ---------------------------------------------------------------------------
-- Reporting views (Superset datasets). Plain views of joins plus scalar
-- columns only — no DISTINCT / GROUP BY / window functions — so Postgres can
-- push Superset's WHERE / LIMIT down into the base tables and their indexes;
-- aggregation is left to Superset.
--
-- Collections are joined through collection_item. An item's name always sits
-- under its collection key, so in practice each item has exactly one
-- collection, but the schema allows several: an item in N collections shows
-- up N times, so count items with COUNT(DISTINCT item_id).
--
-- item_subpath is the item's name relative to its collection key (e.g.
-- "latest/tree/quarter-mile"); NULL for collection-level rows or an item
-- whose name doesn't sit under the joined collection.
--
-- CREATE OR REPLACE VIEW can only append columns; removing, renaming or
-- retyping one needs a DROP VIEW first.
-- ---------------------------------------------------------------------------

-- One row per (item, collection) membership; items with no collection get
-- NULL collection columns. ark is the item's most recently recorded ARK
-- (same rule as collection_registry.item_ark()).
CREATE OR REPLACE VIEW collection_registry.item_view AS
SELECT
    i.id               AS item_id,
    i.name             AS item_name,
    i.created_at       AS item_created_at,
    i.last_updated_at  AS item_last_updated_at,
    ark.id_value       AS ark,
    c.id               AS collection_id,
    c.name             AS collection_name,
    c.group_name,
    c.slug,
    c.source_type,
    c.status           AS collection_status,
    c.workflow_tags,
    ci.created_at      AS linked_at,
    CASE WHEN starts_with(i.name, c.name || '/')
         THEN substr(i.name, length(c.name) + 2) END AS item_subpath
FROM collection_registry.item i
LEFT JOIN collection_registry.collection_item ci ON ci.item_id = i.id
LEFT JOIN collection_registry.collection c ON c.id = ci.collection_id
LEFT JOIN LATERAL (
    SELECT ii.id_value
    FROM collection_registry.item_identifiers ii
    WHERE ii.item_id = i.id AND ii.id_type = 'ark'
    ORDER BY ii.created_at DESC, ii.id DESC
    LIMIT 1
) ark ON true;

-- One row per pending queue row. Written as a UNION ALL of the item-level
-- and collection-level branches (rather than joining collection on
-- COALESCE(q.collection_id, ci.collection_id)) so each branch's joins stay
-- plain column equalities — a collection_name filter can then drive
-- collection -> collection_item -> job_queue through indexes. Postgres pushes
-- outer WHERE clauses into both branches. trigger / batch / force are lifted
-- out of config (see enqueue_collection()).
CREATE OR REPLACE VIEW collection_registry.job_queue_view AS
SELECT
    q.id,
    q.job_name,
    'item'::text       AS target_type,
    i.id               AS item_id,
    i.name             AS item_name,
    c.id               AS collection_id,
    c.name             AS collection_name,
    c.group_name,
    c.slug,
    c.source_type,
    q.created_at,
    now() - q.created_at AS age,
    q.config,
    q.config->>'trigger' AS trigger,
    q.config->>'batch'   AS batch,
    COALESCE((q.config->>'force')::boolean, false) AS force,
    CASE WHEN starts_with(i.name, c.name || '/')
         THEN substr(i.name, length(c.name) + 2) END AS item_subpath
FROM collection_registry.job_queue q
JOIN collection_registry.item i ON i.id = q.item_id
LEFT JOIN collection_registry.collection_item ci ON ci.item_id = q.item_id
LEFT JOIN collection_registry.collection c ON c.id = ci.collection_id
UNION ALL
SELECT
    q.id,
    q.job_name,
    'collection'::text AS target_type,
    NULL::uuid         AS item_id,
    NULL::text         AS item_name,
    c.id               AS collection_id,
    c.name             AS collection_name,
    c.group_name,
    c.slug,
    c.source_type,
    q.created_at,
    now() - q.created_at AS age,
    q.config,
    q.config->>'trigger' AS trigger,
    q.config->>'batch'   AS batch,
    COALESCE((q.config->>'force')::boolean, false) AS force,
    NULL::text         AS item_subpath
FROM collection_registry.job_queue q
JOIN collection_registry.collection c ON c.id = q.collection_id;

-- One row per job_result row (each job's latest result per target), split
-- into item / collection branches like job_queue_view. status / error /
-- run_id / finished_at are lifted out of result (see record_result());
-- finished_at is only cast when it looks like an ISO timestamp, so one
-- malformed value can't break the whole view. Collection-level results
-- (e.g. collection_rollup_job) keep their own fields in result.
CREATE OR REPLACE VIEW collection_registry.job_result_view AS
SELECT
    r.id,
    r.job_name,
    'item'::text       AS target_type,
    i.id               AS item_id,
    i.name             AS item_name,
    ark.id_value       AS ark,
    c.id               AS collection_id,
    c.name             AS collection_name,
    c.group_name,
    c.slug,
    c.source_type,
    r.updated_at,
    r.result,
    r.result->>'status' AS status,
    r.result->>'error'  AS error,
    r.result->>'run_id' AS run_id,
    CASE WHEN r.result->>'finished_at' ~ '^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}'
         THEN (r.result->>'finished_at')::timestamptz END AS finished_at,
    CASE WHEN starts_with(i.name, c.name || '/')
         THEN substr(i.name, length(c.name) + 2) END AS item_subpath
FROM collection_registry.job_result r
JOIN collection_registry.item i ON i.id = r.item_id
LEFT JOIN collection_registry.collection_item ci ON ci.item_id = r.item_id
LEFT JOIN collection_registry.collection c ON c.id = ci.collection_id
LEFT JOIN LATERAL (
    SELECT ii.id_value
    FROM collection_registry.item_identifiers ii
    WHERE ii.item_id = r.item_id AND ii.id_type = 'ark'
    ORDER BY ii.created_at DESC, ii.id DESC
    LIMIT 1
) ark ON true
UNION ALL
SELECT
    r.id,
    r.job_name,
    'collection'::text AS target_type,
    NULL::uuid         AS item_id,
    NULL::text         AS item_name,
    NULL::text         AS ark,
    c.id               AS collection_id,
    c.name             AS collection_name,
    c.group_name,
    c.slug,
    c.source_type,
    r.updated_at,
    r.result,
    r.result->>'status' AS status,
    r.result->>'error'  AS error,
    r.result->>'run_id' AS run_id,
    CASE WHEN r.result->>'finished_at' ~ '^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}'
         THEN (r.result->>'finished_at')::timestamptz END AS finished_at,
    NULL::text         AS item_subpath
FROM collection_registry.job_result r
JOIN collection_registry.collection c ON c.id = r.collection_id;

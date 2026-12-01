-- directory/init.sql
-- The Haystack Directory: which store holds which photo.
-- One row per photo. In Stage 5 we add more replicas to the JSON array.

CREATE TABLE IF NOT EXISTS photos (
    photo_id     TEXT        PRIMARY KEY,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted      BOOLEAN     NOT NULL DEFAULT false,
    -- replicas is a JSON array of {"store_id": "...", "url": "..."}
    -- Example: [{"store_id":"store1","url":"http://store1:8001/photos/abc"}]
    replicas     JSONB       NOT NULL DEFAULT '[]'::jsonb
);

-- Fast lookup of "is this photo deleted".
CREATE INDEX IF NOT EXISTS photos_deleted_idx ON photos (deleted);
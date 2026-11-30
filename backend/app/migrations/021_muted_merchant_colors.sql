-- The v1 application serialized all supplier color edits using this catalog row.
SELECT revision FROM ws_catalog WHERE singleton FOR UPDATE;

-- Existing assignments and future inserts from an older client start protected.
ALTER TABLE ws_merchant_colors
    ADD COLUMN color_origin text NOT NULL DEFAULT 'legacy_unknown'
        CHECK (color_origin IN ('legacy_unknown','legacy_review','automatic','operator')),
    ADD COLUMN color_palette_version smallint NOT NULL DEFAULT 0,
    ADD CONSTRAINT ws_color_origin_version CHECK (
        (color_origin='automatic' AND color_palette_version>0)
        OR (color_origin<>'automatic' AND color_palette_version=0)
    );

-- In v1 a successful explicit color save was logged without individual supplier IDs.
-- With an incomplete audit or any such save, ownership cannot be safely reconstructed.
DO $$
BEGIN
    IF to_regclass('ws_audit') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM ws_audit WHERE action='admin.bootstrap')
           AND NOT EXISTS (SELECT 1 FROM ws_audit WHERE action='colors.update') THEN
            UPDATE ws_merchant_colors SET color_origin='legacy_review';
        END IF;
    END IF;
END
$$;

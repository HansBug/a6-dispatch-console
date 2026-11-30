-- Register only the native admin menu item. Keep unrelated settings and operators' other menu entries.
BEGIN;
INSERT INTO settings(key, value) VALUES ('custom_menu_items', '[]') ON CONFLICT (key) DO NOTHING;
DO $menu$
DECLARE
    items jsonb;
    menu_id constant text := 'a6-purchase-budget';
    menu_url constant text := 'md:a6-purchase-budget';
    existing_count integer;
    next_order integer;
    item_index integer;
BEGIN
    SELECT value::jsonb INTO STRICT items FROM settings WHERE key='custom_menu_items' FOR UPDATE;
    IF jsonb_typeof(items) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Unexpected Sub2API custom menu data';
    END IF;
    SELECT count(*) INTO existing_count FROM jsonb_array_elements(items) AS entry
      WHERE entry->>'id'=menu_id OR entry->>'url'=menu_url OR entry->>'page_slug'=menu_id;
    IF existing_count=1 AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(items) AS entry WHERE entry->>'id'=menu_id
        AND entry->>'url'=menu_url AND coalesce(nullif(entry->>'page_slug',''),menu_id)=menu_id
        AND entry->>'visibility'='admin'
    ) THEN
        SELECT ord-1 INTO item_index FROM jsonb_array_elements(items) WITH ORDINALITY AS t(entry,ord)
          WHERE entry->>'id'=menu_id AND entry->>'label'='A6 采购额度';
        IF item_index IS NOT NULL THEN
            UPDATE settings SET updated_at=now(), value=jsonb_set(items,ARRAY[item_index::text,'label'],
                to_jsonb('A6 采购与派单'::text))::text WHERE key='custom_menu_items';
        END IF;
        RETURN;
    END IF;
    IF existing_count>0 OR jsonb_array_length(items)>=20 THEN
        RAISE EXCEPTION 'Custom menu conflict or no free entry';
    END IF;
    SELECT coalesce(max((entry->>'sort_order')::int),-1)+1 INTO next_order FROM jsonb_array_elements(items) AS entry;
    UPDATE settings SET updated_at=now(), value=(items || jsonb_build_array(jsonb_build_object(
        'id',menu_id, 'url',menu_url, 'label','A6 采购与派单', 'visibility','admin',
        'sort_order',next_order, 'icon_svg','', 'hide_open_button',true
    )))::text WHERE key='custom_menu_items';
END
$menu$;
COMMIT;

-- Data source row added by the retired revision 20260920_0002.
INSERT INTO data_sources (code, display_name, base_url)
VALUES ('capspace', 'CapSpace', 'https://cap-space.com')
ON CONFLICT (code) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    base_url = EXCLUDED.base_url;

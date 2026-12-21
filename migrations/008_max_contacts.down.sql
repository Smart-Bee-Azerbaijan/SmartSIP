UPDATE extensions SET aor_opts = replace(aor_opts, '["max_contacts", "5"]', '["max_contacts", "3"]');
UPDATE settings SET value = replace(value, '["max_contacts", "5"]', '["max_contacts", "3"]') WHERE key = 'default_profile';

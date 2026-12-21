-- SmartSIP 0.9.1: one person uses a desk app, a phone and a second computer, and a reconnecting app
-- briefly holds two contacts, so three per extension ran out and the next registration was refused.
UPDATE extensions SET aor_opts = replace(aor_opts, '["max_contacts", "3"]', '["max_contacts", "5"]');
UPDATE settings SET value = replace(value, '["max_contacts", "3"]', '["max_contacts", "5"]') WHERE key = 'default_profile';

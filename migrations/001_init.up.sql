-- SmartSIP 0.2: settings, extensions owned by SmartSIP, and an audit trail of changes.
CREATE TABLE settings(
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE extensions(
  ext           TEXT PRIMARY KEY,
  name          TEXT NOT NULL DEFAULT '',
  password      TEXT NOT NULL,
  auth_user     TEXT NOT NULL,
  auth_name     TEXT NOT NULL,
  aor_name      TEXT NOT NULL,
  endpoint_opts TEXT NOT NULL,  -- JSON [[key, value], ...] written verbatim to the endpoint section
  auth_opts     TEXT NOT NULL,
  aor_opts      TEXT NOT NULL,
  created       TEXT NOT NULL,
  updated       TEXT NOT NULL
);

CREATE TABLE audit(
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  at     TEXT NOT NULL,
  action TEXT NOT NULL,
  ext    TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);

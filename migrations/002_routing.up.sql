-- SmartSIP 0.3: SIP trunks and call routing owned by SmartSIP.
CREATE TABLE trunks(
  name      TEXT PRIMARY KEY,
  server    TEXT NOT NULL,              -- provider domain or address
  proxy     TEXT NOT NULL DEFAULT '',   -- optional outbound proxy, host[:port]
  number    TEXT NOT NULL,              -- our number at the provider (From user)
  username  TEXT NOT NULL,
  password  TEXT NOT NULL,
  transport TEXT NOT NULL DEFAULT '',
  register  INTEGER NOT NULL DEFAULT 1,
  extra     TEXT NOT NULL,              -- JSON: options per section that the form does not cover, kept verbatim
  created   TEXT NOT NULL,
  updated   TEXT NOT NULL
);

CREATE TABLE inbound_routes(
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  numbers TEXT NOT NULL,                -- JSON list of dialled numbers (DIDs) that share this route
  dest    TEXT NOT NULL,                -- JSON list of extensions that ring together
  timeout INTEGER NOT NULL DEFAULT 30,
  created TEXT NOT NULL,
  updated TEXT NOT NULL
);

CREATE TABLE outbound_rules(
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  name     TEXT NOT NULL DEFAULT '',
  pattern  TEXT NOT NULL UNIQUE,        -- Asterisk dial pattern, e.g. _9XXXXXXX
  strip    INTEGER NOT NULL DEFAULT 0,  -- leading digits removed before dialling
  prepend  TEXT NOT NULL DEFAULT '',
  trunk    TEXT NOT NULL,
  timeout  INTEGER NOT NULL DEFAULT 60,
  position INTEGER NOT NULL DEFAULT 0,
  created  TEXT NOT NULL,
  updated  TEXT NOT NULL
);

DELETE FROM push_tokens WHERE provider <> 'apns';
CREATE TABLE push_tokens_old(
  token   TEXT PRIMARY KEY,
  ext     TEXT NOT NULL,
  sandbox INTEGER NOT NULL DEFAULT 0,
  updated TEXT NOT NULL
);
INSERT INTO push_tokens_old SELECT token, ext, sandbox, updated FROM push_tokens;
DROP TABLE push_tokens;
ALTER TABLE push_tokens_old RENAME TO push_tokens;

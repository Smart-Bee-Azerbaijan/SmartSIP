-- SmartSIP 0.13: extensions can be grouped by company, so the list shows who works where.
CREATE TABLE companies(
  name     TEXT PRIMARY KEY,
  position INTEGER NOT NULL DEFAULT 0,
  created  TEXT NOT NULL
);
ALTER TABLE extensions ADD COLUMN company TEXT NOT NULL DEFAULT '';

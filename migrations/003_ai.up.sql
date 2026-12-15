-- SmartSIP 0.6: what the AI assistant knows (skills) and the messages it takes for the office.
CREATE TABLE ai_skills(
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  name    TEXT NOT NULL UNIQUE,
  body    TEXT NOT NULL,                -- plain text: facts and rules, added to the instructions of every call
  enabled INTEGER NOT NULL DEFAULT 1,
  created TEXT NOT NULL,
  updated TEXT NOT NULL
);

CREATE TABLE ai_messages(
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  at     TEXT NOT NULL,
  caller TEXT NOT NULL DEFAULT '',      -- caller ID of the call
  name   TEXT NOT NULL DEFAULT '',
  phone  TEXT NOT NULL DEFAULT '',      -- number the caller asked to be called back on
  body   TEXT NOT NULL,
  done   INTEGER NOT NULL DEFAULT 0
);

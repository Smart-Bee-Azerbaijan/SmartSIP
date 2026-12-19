-- SmartSIP 0.8.5: text messages the AI operator sent because the caller asked for one (also the source of the daily limits).
CREATE TABLE ai_sms(
  id     INTEGER PRIMARY KEY,
  at     TEXT NOT NULL,                 -- local time, YYYY-MM-DD HH:MM:SS
  caller TEXT NOT NULL DEFAULT '',      -- number the call came from
  phone  TEXT NOT NULL,                 -- number the message went to, digits with country code
  body   TEXT NOT NULL,
  ok     INTEGER NOT NULL DEFAULT 0,    -- 1: the gateway accepted it
  info   TEXT NOT NULL DEFAULT ''       -- gateway message id, or why it failed
);
CREATE INDEX ai_sms_at ON ai_sms(at);

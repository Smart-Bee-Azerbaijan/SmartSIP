-- SmartSIP 0.8.7: one row per call the AI operator answered: how long it talked and what the model used (source of the daily cost report).
CREATE TABLE ai_calls(
  id         INTEGER PRIMARY KEY,
  at         TEXT NOT NULL,                 -- local time the call started, YYYY-MM-DD HH:MM:SS
  caller     TEXT NOT NULL DEFAULT '',      -- number the call came from
  seconds    INTEGER NOT NULL DEFAULT 0,    -- length of the call
  engine     TEXT NOT NULL DEFAULT '',      -- gemini | elevenlabs
  model      TEXT NOT NULL DEFAULT '',
  tokens_in  INTEGER NOT NULL DEFAULT 0,    -- all prompt tokens the model reported
  tokens_out INTEGER NOT NULL DEFAULT 0,    -- all response tokens the model reported
  audio_in   INTEGER,                       -- audio part of tokens_in; NULL: the model gave no split
  audio_out  INTEGER,                       -- audio part of tokens_out; NULL: the model gave no split
  result     TEXT NOT NULL DEFAULT ''       -- why the call ended
);
CREATE INDEX ai_calls_at ON ai_calls(at);

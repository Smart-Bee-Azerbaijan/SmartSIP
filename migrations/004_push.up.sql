-- SmartSIP 0.8: iPhones to wake with an Apple VoIP push when their extension is called.
CREATE TABLE push_tokens(
  token   TEXT PRIMARY KEY,             -- APNs device token, hex
  ext     TEXT NOT NULL,                -- extension the phone registered as last
  sandbox INTEGER NOT NULL DEFAULT 0,   -- 1: token belongs to a development build
  updated TEXT NOT NULL
);

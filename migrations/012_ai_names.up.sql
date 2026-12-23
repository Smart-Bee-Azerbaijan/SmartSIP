-- SmartSIP 0.14.4: the name a caller gave on this line, so the next call greets them by it. Kept per line: one company's caller is not named on another's.
CREATE TABLE ai_names(
  ext     TEXT NOT NULL,                 -- operator line (AI extension)
  phone   TEXT NOT NULL,                 -- last 9 digits of the caller's number, or an internal extension
  name    TEXT NOT NULL,
  updated TEXT NOT NULL,
  PRIMARY KEY(ext, phone)
);

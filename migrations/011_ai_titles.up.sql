-- SmartSIP 0.14.3: how to address a known caller (bəy | xanım), learned from the name, the voice or the caller's own correction.
CREATE TABLE ai_titles(
  phone   TEXT PRIMARY KEY,              -- last 9 digits of the caller's number
  name    TEXT NOT NULL,                 -- first name the title belongs to; another name on the same number does not inherit it
  title   TEXT NOT NULL CHECK(title IN ('bəy', 'xanım')),
  basis   TEXT NOT NULL CHECK(basis IN ('name', 'voice', 'caller')),
  updated TEXT NOT NULL
);

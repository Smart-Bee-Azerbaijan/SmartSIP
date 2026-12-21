-- SmartSIP 0.10: Android phones are woken with a Firebase push, so a token needs to say which service it belongs to.
ALTER TABLE push_tokens ADD COLUMN provider TEXT NOT NULL DEFAULT 'apns';   -- apns | fcm

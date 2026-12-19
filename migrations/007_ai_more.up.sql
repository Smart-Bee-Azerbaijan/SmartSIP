-- SmartSIP 0.9: skills the operator opens only when a call needs them, and a short summary of every AI call.
ALTER TABLE ai_skills ADD COLUMN lazy INTEGER NOT NULL DEFAULT 0;   -- 1: only a short description is in the instructions; the text is fetched during the call
ALTER TABLE ai_calls ADD COLUMN summary TEXT NOT NULL DEFAULT '';   -- what the caller wanted and how it ended; the conversation itself is not kept
